"""Deterministic corridor detection: one CorridorFrame per `as_of`, computed only from DB rows.

No wall clock anywhere: every query filters on `as_of` (polls.completed_at, *.received_at,
ticks.tick_closed_at) and orders its rows, so the same tables and `as_of` give the same frame.
"""

import itertools
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal, NamedTuple
from zoneinfo import ZoneInfo

import duckdb

from app.config import DETECTION_CONFIG, DetectionConfig
from app.corridors import CURATED_CORRIDORS
from app.gtfs_etl import haversine_m
from app.schemas import CorridorFrame, EvidenceRecord, FeedHealthStatus

SeriesKind = Literal["bikes", "docks"]
Severity = Literal["low", "medium", "high"]

CITYWIDE = "citywide"
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_AMBIGUOUS = "ambiguous"
_INACTIVE_STU = ("SKIPPED", "CANCELED", "NO_DATA")


# ---------------------------------------------------------------- service dates


def service_day_origin_epoch(service_date: date, tz: ZoneInfo) -> int:
    """GTFS "noon minus 12h": correct on 23h (spring-forward) and 25h (fall-back) days."""
    noon = datetime(service_date.year, service_date.month, service_date.day, 12, tzinfo=tz)
    return int(noon.timestamp()) - 43200


def active_service_ids(con: duckdb.DuckDBPyConnection, service_date: date) -> set[str]:
    """calendar weekday + date range, then calendar_dates adds (1) and removes (2)."""
    ymd = service_date.strftime("%Y%m%d")
    weekday = _WEEKDAYS[service_date.weekday()]
    active = {
        r[0]
        for r in con.execute(
            f"SELECT service_id FROM calendar WHERE {weekday} = 1 "
            "AND start_date <= ? AND end_date >= ? ORDER BY service_id",
            [ymd, ymd],
        ).fetchall()
    }
    for service_id, exception_type in con.execute(
        "SELECT service_id, exception_type FROM calendar_dates WHERE date = ? "
        "ORDER BY service_id, exception_type",
        [ymd],
    ).fetchall():
        if exception_type == 1:
            active.add(service_id)
        elif exception_type == 2:
            active.discard(service_id)
    return active


class _Trip(NamedTuple):
    trip_id: str
    service_date: str  # YYYYMMDD
    route_id: str
    direction_id: int | None
    block_id: str | None
    start: int  # epoch
    end: int  # epoch
    origin: int  # service-day origin epoch


TripKey = tuple[str, str]  # (trip_id, service_date)


class _Schedule:
    """Scheduled trip instances near `as_of`, and RT -> (trip_id, service_date) resolution."""

    def __init__(
        self, con: duckdb.DuckDBPyConnection, as_of: int, lo: int, hi: int, tz: ZoneInfo
    ) -> None:
        row = con.execute("SELECT COALESCE(MAX(end_sec), 86400) FROM trip_spans").fetchone()
        lookback_days = max(1, int(row[0] if row else 86400) // 86400)
        local = datetime.fromtimestamp(as_of, tz).date()
        self.trips: dict[TripKey, _Trip] = {}
        self.by_trip_id: dict[str, list[_Trip]] = defaultdict(list)
        for d in (local - timedelta(days=n) for n in range(lookback_days, -2, -1)):
            services = sorted(active_service_ids(con, d))
            if not services:
                continue
            origin = service_day_origin_epoch(d, tz)
            ymd = d.strftime("%Y%m%d")
            for trip_id, route_id, direction_id, block_id, start_sec, end_sec in con.execute(
                "SELECT trip_id, route_id, direction_id, block_id, start_sec, end_sec "
                "FROM trip_spans WHERE service_id IN (SELECT unnest(?::VARCHAR[])) "
                "AND start_sec <= ? AND end_sec >= ? ORDER BY trip_id",
                [services, hi - origin, lo - origin],
            ).fetchall():
                trip = _Trip(
                    trip_id,
                    ymd,
                    route_id,
                    direction_id,
                    block_id or None,
                    origin + start_sec,
                    origin + end_sec,
                    origin,
                )
                self.trips[(trip_id, ymd)] = trip
                self.by_trip_id[trip_id].append(trip)

    def resolve(self, trip_id: str, start_date: str | None, t: int) -> _Trip | str | None:
        """The scheduled instance an RT row refers to; `_AMBIGUOUS` if it can't be told."""
        if start_date:
            return self.trips.get((trip_id, start_date))
        near = [
            trip
            for trip in self.by_trip_id.get(trip_id, ())
            if trip.start - 3600 <= t <= trip.end + 3600
        ]
        if len(near) > 1:
            return _AMBIGUOUS
        return near[0] if near else None


# ---------------------------------------------------------------- Indego forecast


@dataclass(frozen=True)
class StationForecast:
    station_id: str
    series_kind: SeriesKind
    as_of: int
    current_value: int
    projected_value: float
    slope_per_s: float
    delta: int
    report_count: int
    onset_ts: int | None
    effective_capacity: int
    rebalance_reset: bool


def forecast_station_series(
    station_id: str,
    series_kind: SeriesKind,
    points: Sequence[tuple[int, int]],
    *,
    as_of: int,
    effective_capacity: int,
    config: DetectionConfig = DETECTION_CONFIG,
) -> StationForecast | None:
    """OLS line through (last_reported, value) since the last rebalance jump, projected
    `indego_forecast_horizon_s` past `as_of`. None when the window is too short or flat."""
    first_by_ts: dict[int, int] = {}
    for ts, value in points:
        first_by_ts.setdefault(ts, value)
    pts = sorted(first_by_ts.items())

    start, rebalance_reset = 0, False
    for i in range(1, len(pts)):
        if abs(pts[i][1] - pts[i - 1][1]) >= config.indego_rebalance_jump:
            start, rebalance_reset = i, True
    window = pts[start:]
    if len(window) < config.indego_min_reports or window[-1][0] <= window[0][0]:
        return None
    delta = window[-1][1] - window[0][1]
    if abs(delta) < config.indego_min_delta:
        return None

    t0 = window[0][0]
    xs = [float(ts - t0) for ts, _ in window]
    ys = [float(v) for _, v in window]
    mean_x, mean_y = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx
    intercept = mean_y - slope * mean_x
    raw = intercept + slope * (as_of + config.indego_forecast_horizon_s - t0)
    projected = min(max(raw, 0.0), float(max(effective_capacity, 0)))

    sign = 1 if delta > 0 else -1
    onset_ts = next(
        (
            window[i][0]
            for i in range(1, len(window))
            if (window[i][1] - window[i - 1][1]) * sign > 0
        ),
        None,
    )
    return StationForecast(
        station_id=station_id,
        series_kind=series_kind,
        as_of=as_of,
        current_value=window[-1][1],
        projected_value=projected,
        slope_per_s=slope,
        delta=delta,
        report_count=len(window),
        onset_ts=onset_ts,
        effective_capacity=effective_capacity,
        rebalance_reset=rebalance_reset,
    )


def _dock_severity(projected: float, capacity: int) -> Severity | None:
    """None when the projection isn't low enough to report."""
    if projected > max(2.0, 0.30 * capacity):
        return None
    if projected <= max(1.0, 0.10 * capacity):
        return "high"
    if projected <= max(2.0, 0.20 * capacity):
        return "medium"
    return "low"


# ---------------------------------------------------------------- feed health


class _Poll(NamedTuple):
    poll_id: str
    tick_id: str
    feed: str
    completed_at: int
    header_ts: int | None
    max_entity_ts: int | None
    ok: bool
    error_code: str | None
    tick_closed_at: int | None = None


def _fresh(poll: _Poll | None, t: int, limit_s: int) -> bool:
    return (
        poll is not None
        and poll.ok
        and poll.header_ts is not None
        and t - poll.header_ts <= limit_s
    )


def _feed_health(poll: _Poll | None, ts: int | None, as_of: int, limit_s: int) -> FeedHealthStatus:
    if poll is None:
        return FeedHealthStatus(status="unknown", ok=False)
    age = as_of - ts if ts is not None else None
    healthy = poll.ok and age is not None and age <= limit_s
    return FeedHealthStatus(
        status="healthy" if healthy else "degraded",
        ok=poll.ok,
        last_completed_at=poll.completed_at,
        last_header_ts=ts,
        age_s=age,
        error_code=poll.error_code if not poll.ok else (None if healthy else "stale"),
    )


# ---------------------------------------------------------------- frame state


@dataclass
class _Observed:
    """One poll's RT rows resolved to scheduled instances."""

    gps: dict[TripKey, tuple[float | None, float | None, int]] = field(default_factory=dict)
    predicted: set[TripKey] = field(default_factory=set)
    canceled: set[TripKey] = field(default_factory=set)
    ambiguous: int = 0
    ambiguous_trips: set[str] = field(default_factory=set)


@dataclass
class _GhostGap:
    corridor_id: str
    route_id: str
    trip_key: str  # stable evidence_id key (trip_id, or "t1-t2" for bunching)
    trip_id: str  # primary trip_id for EvidenceRecord.trip_id
    trip_ids: tuple[str, ...]
    gap_start_ts: int
    stop_ids: tuple[str, ...]


def _distance_m(
    a: tuple[float | None, float | None], b: tuple[float | None, float | None]
) -> float:
    if a[0] is None or a[1] is None or b[0] is None or b[1] is None:
        return math.inf
    return haversine_m(a[0], a[1], b[0], b[1])


class _Detector:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        as_of: int,
        recording_id: str,
        config: DetectionConfig,
    ) -> None:
        self.con = con
        self.as_of = as_of
        self.recording_id = recording_id
        self.cfg = config
        self.tz = ZoneInfo(config.timezone)
        self.gate: dict[str, str] = {}
        self.evidence: dict[str, EvidenceRecord] = {}
        self.window_lo = as_of - config.linkage_warmup_s
        self._curated_stops: dict[tuple[str, str], list[tuple[int, str, int, int]]] = {}

    def q(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return self.con.execute(sql, list(params)).fetchall()

    def emit(self, record: EvidenceRecord) -> None:
        self.evidence.setdefault(record.evidence_id, record)

    # -------------------------------------------------------- static lookups

    def load_static(self) -> None:
        known = [c.corridor_id for c in CURATED_CORRIDORS]
        cst_corridors = [
            r[0]
            for r in self.q(
                "SELECT DISTINCT corridor_id FROM curated_stop_times ORDER BY corridor_id"
            )
        ]
        if cst_corridors:
            self.corridor_ids = [c for c in known if c in cst_corridors] + [
                c for c in cst_corridors if c not in known
            ]
            route_pairs = self.q(
                "SELECT DISTINCT route_id, corridor_id FROM curated_stop_times "
                "ORDER BY route_id, corridor_id"
            )
        else:
            self.corridor_ids = known
            route_pairs = sorted((r, c.corridor_id) for c in CURATED_CORRIDORS for r in c.route_ids)
        order = {c: i for i, c in enumerate(self.corridor_ids)}
        route_corridors: dict[str, list[str]] = defaultdict(list)
        for route_id, corridor_id in route_pairs:
            route_corridors[route_id].append(corridor_id)
        self.route_corridors = {
            r: tuple(sorted(cs, key=lambda c: order.get(c, len(order))))
            for r, cs in route_corridors.items()
        }

        extra = list(self.cfg.extra_bus_route_names)
        self.bus_routes = {
            r[0]
            for r in self.q(
                "SELECT route_id FROM routes WHERE route_type = ? "
                "OR route_id IN (SELECT unnest(?::VARCHAR[])) "
                "OR route_short_name IN (SELECT unnest(?::VARCHAR[])) ORDER BY route_id",
                [self.cfg.route_type_bus, extra, extra],
            )
        }
        self.stops = {
            sid: (name, lat, lon)
            for sid, name, lat, lon in self.q(
                "SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops "
                "WHERE stop_id IN (SELECT DISTINCT stop_id FROM curated_stop_times) "
                "ORDER BY stop_id"
            )
        }
        self.stations = {
            sid: (name, lat, lon, cap)
            for sid, name, lat, lon, cap in self.q(
                "SELECT station_id, name, lat, lon, capacity FROM station_information "
                "ORDER BY station_id"
            )
        }
        self.adjacency: dict[tuple[str, str], list[tuple[float, str]]] = defaultdict(list)
        for corridor_id, stop_id, station_id, dist in self.q(
            "SELECT corridor_id, stop_id, station_id, distance_m FROM stop_station_adjacency "
            "WHERE distance_m <= ? ORDER BY corridor_id, stop_id, distance_m, station_id",
            [self.cfg.adjacency_radius_m],
        ):
            self.adjacency[(corridor_id, stop_id)].append((dist, station_id))

        lo = self.window_lo - 3600
        self.schedule = _Schedule(self.con, self.as_of, lo, self.as_of + 3600, self.tz)
        self.blocks: dict[tuple[str, str], list[_Trip]] = defaultdict(list)
        for trip in self.schedule.trips.values():
            if trip.block_id:
                self.blocks[(trip.block_id, trip.service_date)].append(trip)

    def corridors_for(self, route_id: str) -> tuple[str, ...]:
        return self.route_corridors.get(route_id, (CITYWIDE,))

    def curated_stops(self, corridor_id: str, trip: _Trip) -> list[tuple[int, str, int, int]]:
        """(stop_sequence, stop_id, arrival_sec, departure_sec) of a trip on a corridor."""
        key = (corridor_id, trip.trip_id)
        if key not in self._curated_stops:
            self._curated_stops[key] = [
                (seq, sid, arr, dep)
                for seq, sid, arr, dep in self.q(
                    "SELECT stop_sequence, stop_id, arrival_sec, departure_sec "
                    "FROM curated_stop_times WHERE corridor_id = ? AND trip_id = ? "
                    "ORDER BY stop_sequence, stop_id",
                    [corridor_id, trip.trip_id],
                )
            ]
        return self._curated_stops[key]

    # -------------------------------------------------------- readiness + feeds

    def readiness(self) -> tuple[bool, bool]:
        row = self.q(
            "SELECT MIN(tick_closed_at) FROM ticks WHERE tick_closed_at <= ?", [self.as_of]
        )
        earliest = row[0][0] if row else None
        if earliest is None:
            row = self.q(
                "SELECT MIN(completed_at) FROM polls WHERE completed_at <= ?", [self.as_of]
            )
            earliest = row[0][0] if row else None
        elapsed = self.as_of - earliest if earliest is not None else 0
        core = elapsed >= self.cfg.core_warmup_s
        linkage = elapsed >= self.cfg.linkage_warmup_s
        self.gate["warmup"] = "ready" if linkage else "core_only" if core else "warming_up"
        return core, linkage

    def feeds(self) -> dict[str, FeedHealthStatus]:
        self.polls = [
            _Poll(*r)
            for r in self.q(
                "SELECT p.poll_id, p.tick_id, p.feed, p.completed_at, p.header_ts, "
                "p.max_entity_ts, p.ok, p.error_code, t.tick_closed_at "
                "FROM polls p LEFT JOIN ticks t "
                "ON t.tick_id = p.tick_id AND t.tick_closed_at <= ? "
                "WHERE p.completed_at <= ? ORDER BY p.completed_at, p.poll_id",
                [self.as_of, self.as_of],
            )
        ]
        latest: dict[str, _Poll] = {p.feed: p for p in self.polls}
        v, tu, ss = latest.get("vehicles"), latest.get("trip_updates"), latest.get("station_status")
        last_reported = None
        if ss is not None:
            last_reported = ss.max_entity_ts
            if last_reported is None:
                row = self.q(
                    "SELECT MAX(last_reported) FROM station_status "
                    "WHERE poll_id = ? AND received_at <= ?",
                    [ss.poll_id, self.as_of],
                )
                last_reported = row[0][0] if row else None
        health = {
            "vehicles": _feed_health(
                v, v.header_ts if v else None, self.as_of, self.cfg.septa_freshness_s
            ),
            "trip_updates": _feed_health(
                tu, tu.header_ts if tu else None, self.as_of, self.cfg.septa_freshness_s
            ),
            "station_status": _feed_health(
                ss, last_reported, self.as_of, self.cfg.indego_freshness_s
            ),
        }
        self.septa_healthy = (
            health["vehicles"].status == "healthy" and health["trip_updates"].status == "healthy"
        )
        self.indego_healthy = health["station_status"].status == "healthy"
        self.gate["septa_feeds"] = "healthy" if self.septa_healthy else "degraded"
        self.gate["indego_feed"] = "healthy" if self.indego_healthy else "degraded"
        return health

    # -------------------------------------------------------- RT observations

    def load_rt(self) -> None:
        """Vehicle / trip-update rows for every SEPTA poll in the 30-minute linkage window."""
        tu_by_tick = {p.tick_id: p for p in self.polls if p.feed == "trip_updates"}
        self.steps: list[tuple[_Poll, _Poll | None]] = []
        last_tu: _Poll | None = None
        for p in self.polls:
            if p.feed == "trip_updates":
                last_tu = p
            elif p.feed == "vehicles":
                step_ts = p.tick_closed_at if p.tick_closed_at is not None else p.completed_at
                if step_ts >= self.window_lo:
                    self.steps.append((p, tu_by_tick.get(p.tick_id, last_tu)))
        latest = {p.feed: p for p in self.polls}
        v_id_set = {v.poll_id for v, _ in self.steps}
        tu_id_set = {tu.poll_id for _, tu in self.steps if tu is not None}
        if "vehicles" in latest:
            v_id_set.add(latest["vehicles"].poll_id)
        if "trip_updates" in latest:
            tu_id_set.add(latest["trip_updates"].poll_id)
        v_ids = sorted(v_id_set)
        tu_ids = sorted(tu_id_set)

        self.vp_rows: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for row in self.q(
            "SELECT poll_id, vehicle_id, trip_id, start_date, route_id, lat, lon, vehicle_ts "
            "FROM vehicle_positions WHERE poll_id IN (SELECT unnest(?::VARCHAR[])) "
            "AND received_at <= ? ORDER BY poll_id, vehicle_id, trip_id, vehicle_ts",
            [v_ids, self.as_of],
        ):
            self.vp_rows[row[0]].append(row[1:])
        self.tu_rows: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for row in self.q(
            "SELECT poll_id, trip_id, start_date, schedule_relationship, trip_ts "
            "FROM trip_updates WHERE poll_id IN (SELECT unnest(?::VARCHAR[])) "
            "AND received_at <= ? ORDER BY poll_id, trip_id, start_date, schedule_relationship",
            [tu_ids, self.as_of],
        ):
            self.tu_rows[row[0]].append(row[1:])
        # Stop-time updates on curated stops, joined to their scheduled curated stop times.
        self.stu_rows: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for row in self.q(
            "SELECT u.poll_id, c.corridor_id, c.route_id, c.direction_id, u.trip_id, "
            "u.start_date, c.stop_id, c.stop_sequence, c.arrival_sec, "
            "COALESCE(u.arrival_time, u.departure_time) AS predicted "
            "FROM stop_time_updates u JOIN curated_stop_times c "
            "ON c.trip_id = u.trip_id AND c.stop_id = u.stop_id "
            "AND (u.stop_sequence IS NULL OR c.stop_sequence = u.stop_sequence) "
            "WHERE u.poll_id IN (SELECT unnest(?::VARCHAR[])) AND u.received_at <= ? "
            "AND u.schedule_relationship NOT IN (SELECT unnest(?::VARCHAR[])) "
            "AND COALESCE(u.arrival_time, u.departure_time) IS NOT NULL "
            "ORDER BY u.poll_id, c.corridor_id, u.trip_id, c.stop_sequence, c.stop_id",
            [tu_ids, self.as_of, list(_INACTIVE_STU)],
        ):
            self.stu_rows[row[0]].append(row[1:])

    def observe(self, v: _Poll, tu: _Poll | None, t: int) -> _Observed:
        obs = _Observed()
        fresh_s = self.cfg.septa_freshness_s
        for _vehicle_id, trip_id, start_date, _route, lat, lon, vehicle_ts in self.vp_rows[
            v.poll_id
        ]:
            if not trip_id:
                continue
            ts = vehicle_ts if vehicle_ts is not None else v.header_ts
            trip = self.schedule.resolve(trip_id, start_date, t)
            if trip == _AMBIGUOUS:
                obs.ambiguous += 1
                obs.ambiguous_trips.add(trip_id)
            elif isinstance(trip, _Trip) and ts is not None and t - ts <= fresh_s:
                obs.gps[(trip.trip_id, trip.service_date)] = (lat, lon, ts)
        if tu is not None:
            for trip_id, start_date, relationship, trip_ts in self.tu_rows[tu.poll_id]:
                trip = self.schedule.resolve(trip_id, start_date, t)
                if trip == _AMBIGUOUS:
                    obs.ambiguous += 1
                    obs.ambiguous_trips.add(trip_id)
                    continue
                if not isinstance(trip, _Trip):
                    continue
                key = (trip.trip_id, trip.service_date)
                if relationship == "CANCELED":
                    obs.canceled.add(key)
                    continue
                ts = trip_ts if trip_ts is not None else tu.header_ts
                if ts is not None and t - ts <= fresh_s:
                    obs.predicted.add(key)
        obs.predicted -= obs.canceled
        return obs

    def mid_trip(self, trip: _Trip, t: int) -> bool:
        return (
            trip.start + self.cfg.ghost_start_grace_s <= t <= trip.end - self.cfg.ghost_end_grace_s
        )

    def prior_block_running(self, trip: _Trip, obs: _Observed) -> bool:
        return trip.block_id is not None and any(
            p.start < trip.start
            and (
                (p.trip_id, p.service_date) in obs.gps
                or (p.trip_id, p.service_date) in obs.predicted
            )
            for p in self.blocks[(trip.block_id, trip.service_date)]
        )

    # -------------------------------------------------------- SEPTA poll walk

    def walk(self) -> None:
        """Advance ghost/stall streaks over the poll timeline: duplicate polls are neutral,
        degraded polls pause, and > degraded_reset_s of degradation (or silence) resets."""
        cfg = self.cfg
        bus_trips = [tr for tr in self.schedule.trips.values() if tr.route_id in self.bus_routes]
        self.streak: dict[TripKey, tuple[int, int]] = {}  # key -> (count, first missing ts)
        self.track: dict[TripKey, list[tuple[float | None, float | None]]] = {}
        self.ghost_gaps: list[tuple[_Trip, int, int]] = []  # (trip, gap_start, confirmed_at)
        self.bunch_seen: dict[tuple[str, str, int | None, str, str], tuple[int, str]] = {}
        degraded_since: int | None = None
        prev_header: int | None = None

        def reset() -> None:
            self.streak.clear()
            self.track.clear()

        for v, tu in self.steps:
            t = max(v.completed_at, tu.completed_at) if tu is not None else v.completed_at
            healthy = _fresh(v, t, cfg.septa_freshness_s) and _fresh(tu, t, cfg.septa_freshness_s)
            if not healthy:
                if degraded_since is None:
                    degraded_since = (
                        min(t, prev_header + cfg.septa_freshness_s)
                        if prev_header is not None
                        else t
                    )
                if t - degraded_since > cfg.degraded_reset_s:
                    reset()
                continue
            if degraded_since is not None:
                if t - degraded_since > cfg.degraded_reset_s:
                    reset()
            elif (
                prev_header is not None
                and t - (prev_header + cfg.septa_freshness_s) > cfg.degraded_reset_s
            ):
                reset()
            degraded_since = None

            obs = self.observe(v, tu, t)
            if tu is not None:
                self.record_bunching(tu, t, obs.canceled)
            header = v.header_ts
            assert header is not None  # _fresh checked it
            if prev_header is not None and header <= prev_header:
                continue  # duplicate poll: neutral
            prev_header = header

            for trip in bus_trips:
                key = (trip.trip_id, trip.service_date)
                missing = (
                    self.mid_trip(trip, t)
                    and trip.trip_id not in obs.ambiguous_trips
                    and key not in obs.gps
                    and key not in obs.predicted
                    and key not in obs.canceled
                    and not self.prior_block_running(trip, obs)
                )
                if not missing:
                    self.streak.pop(key, None)
                    continue
                count, first = self.streak.get(key, (0, t))
                self.streak[key] = (count + 1, first)
                if count + 1 == cfg.ghost_consecutive_polls:
                    self.ghost_gaps.append((trip, first, t))
            for key, (lat, lon, _ts) in obs.gps.items():
                self.track.setdefault(key, []).append((lat, lon))
                self.track[key] = self.track[key][-cfg.stalled_consecutive_polls :]
            for key in [k for k in self.track if k not in obs.gps]:
                del self.track[key]

    # -------------------------------------------------------- gates

    def gates(self, latest_v: _Poll | None) -> None:
        cfg = self.cfg
        self.route_gate: dict[str, str] = {}
        if not self.septa_healthy or latest_v is None:
            self.gate["static_match"] = "not_evaluated"
            return
        rows = [r for r in self.vp_rows[latest_v.poll_id] if r[1]]
        assigned = len(rows)
        if assigned == 0:
            self.gate["static_match"] = "no_assigned_vehicles"
        else:
            trip_ids = sorted({r[1] for r in rows})
            known = {
                r[0]
                for r in self.q(
                    "SELECT trip_id FROM trip_spans WHERE trip_id IN (SELECT unnest(?::VARCHAR[])) "
                    "ORDER BY trip_id",
                    [trip_ids],
                )
            }
            rate = sum(1 for r in rows if r[1] in known) / assigned
            self.gate["static_match_rate"] = f"{rate:.4f}"
            self.gate["static_match"] = (
                "schedule_mismatch" if rate < cfg.min_static_match_rate else "ok"
            )

        scheduled: dict[str, int] = defaultdict(int)
        for trip in self.schedule.trips.values():
            if trip.route_id in self.bus_routes and trip.start <= self.as_of <= trip.end:
                scheduled[trip.route_id] += 1
        vehicles: dict[str, set[str]] = defaultdict(set)
        for vehicle_id, trip_id, start_date, route_id, _lat, _lon, vehicle_ts in rows:
            ts = vehicle_ts if vehicle_ts is not None else latest_v.header_ts
            if ts is None or self.as_of - ts > cfg.septa_freshness_s:
                continue
            if not route_id:
                trip = self.schedule.resolve(trip_id, start_date, self.as_of)
                route_id = trip.route_id if isinstance(trip, _Trip) else None
            if route_id:
                vehicles[route_id].add(vehicle_id or trip_id)
        for route_id, n_sched in sorted(scheduled.items()):
            fresh = len(vehicles[route_id])
            if fresh == 0:
                status = "route_dark"
            elif n_sched >= cfg.route_coverage_min_trips and fresh < max(
                1, math.ceil(cfg.route_coverage_min_ratio * n_sched)
            ):
                status = "insufficient_coverage"
            else:
                status = "ok"
            self.route_gate[route_id] = status
        for route_id in sorted(self.route_corridors):
            self.gate[f"route:{route_id}"] = self.route_gate.get(route_id, "ok")
        for route_id, status in sorted(self.route_gate.items()):
            if route_id not in self.route_corridors and status != "ok":
                self.gate[f"route:{route_id}"] = status

    def ghost_gates_ok(self, route_id: str) -> bool:
        return self.gate.get("static_match") == "ok" and self.route_gate.get(route_id, "ok") == "ok"

    # -------------------------------------------------------- bus detectors

    def expected_stop(
        self, corridor_id: str, trip: _Trip
    ) -> tuple[str | None, float | None, float | None]:
        stops = self.curated_stops(corridor_id, trip)
        if not stops:
            return None, None, None
        nxt = next((s for s in stops if trip.origin + s[2] >= self.as_of), stops[-1])
        name_lat_lon = self.stops.get(nxt[1])
        if name_lat_lon is None:
            return nxt[1], None, None
        return nxt[1], name_lat_lon[1], name_lat_lon[2]

    def bus(self) -> None:
        obs = self.current
        if obs is None:
            return
        if obs.ambiguous:
            self.gate["service_date_ambiguity"] = "ambiguous_service_date"
        cfg = self.cfg
        as_of = self.as_of
        gps_present = set(obs.gps)

        for key, trip in sorted(self.schedule.trips.items()):
            if trip.route_id not in self.bus_routes:
                continue
            route = trip.route_id
            corridors = self.corridors_for(route)
            if key in obs.canceled:
                if trip.end >= as_of and trip.start <= as_of + 3600:
                    for c in corridors:
                        self.emit(
                            EvidenceRecord(
                                evidence_id=f"EV-CANCEL-{c}-{trip.trip_id}",
                                kind="canceled",
                                severity="medium",
                                corridor_id=c,
                                route_id=route,
                                trip_id=trip.trip_id,
                                summary=f"Route {route} trip {trip.trip_id} is canceled in the "
                                "SEPTA trip-updates feed.",
                            )
                        )
                continue
            if (
                not self.mid_trip(trip, as_of)
                or key in gps_present
                or trip.trip_id in obs.ambiguous_trips
            ):
                continue
            if self.prior_block_running(trip, obs):
                kind, code, severity = "late_block_start", "BLOCK", "low"
                text = "has no GPS yet; the previous trip on its block is still running."
            elif key in obs.predicted:
                kind, code, severity = "prediction_available_gps_missing", "NOGPS", "low"
                text = "has arrival predictions but no fresh GPS."
            elif self.streak.get(key, (0, 0))[
                0
            ] >= cfg.ghost_consecutive_polls and self.ghost_gates_ok(route):
                kind, code, severity = "suspected_ghost", "GHOST", "high"
                text = (
                    f"is scheduled mid-trip but missing from GPS and predictions for "
                    f"{self.streak[key][0]} consecutive polls."
                )
            else:
                continue
            for c in corridors:
                stop_id, lat, lon = (
                    self.expected_stop(c, trip) if kind == "suspected_ghost" else (None, None, None)
                )
                self.emit(
                    EvidenceRecord(
                        evidence_id=f"EV-{code}-{c}-{trip.trip_id}",
                        kind=kind,
                        severity=severity,
                        corridor_id=c,
                        route_id=route,
                        trip_id=trip.trip_id,
                        stop_id=stop_id,
                        lat=lat,
                        lon=lon,
                        metric_value=(as_of - self.streak[key][1])
                        if kind == "suspected_ghost"
                        else None,
                        metric_unit="seconds" if kind == "suspected_ghost" else None,
                        summary=f"Route {route} trip {trip.trip_id} {text}",
                    )
                )

    def lateness(self, tu: _Poll) -> None:
        """late / stalled on curated corridors from predicted vs scheduled curated arrivals."""
        obs = self.current
        if obs is None:
            return
        cfg = self.cfg
        as_of = self.as_of
        next_stop: dict[tuple[str, TripKey], tuple[str, int, _Trip]] = {}
        for (
            corridor_id,
            _route,
            _dir,
            trip_id,
            start_date,
            stop_id,
            _seq,
            arr_sec,
            predicted,
        ) in self.stu_rows[tu.poll_id]:
            trip = self.schedule.resolve(trip_id, start_date, as_of)
            if not isinstance(trip, _Trip) or predicted < as_of - 60:
                continue
            k = (corridor_id, (trip.trip_id, trip.service_date))
            if k in next_stop or k[1] in obs.canceled:
                continue
            next_stop[k] = (stop_id, predicted - (trip.origin + arr_sec), trip)

        for (corridor_id, key), (stop_id, delay, trip) in sorted(next_stop.items()):
            if delay <= cfg.late_threshold_s:
                continue
            gps = obs.gps.get(key)
            stalled = gps is not None and self.is_stalled(corridor_id, key, trip, gps)
            lat, lon = (gps[0], gps[1]) if gps else (None, None)
            kind, code = ("stalled", "STALLED") if stalled else ("late", "LATE")
            state = "stopped and" if stalled else "running"
            self.emit(
                EvidenceRecord(
                    evidence_id=f"EV-{code}-{corridor_id}-{trip.trip_id}",
                    kind=kind,
                    severity="high" if stalled else "medium",
                    corridor_id=corridor_id,
                    route_id=trip.route_id,
                    trip_id=trip.trip_id,
                    stop_id=stop_id,
                    lat=lat,
                    lon=lon,
                    metric_value=delay,
                    metric_unit="seconds",
                    summary=f"Route {trip.route_id} trip {trip.trip_id} is {state} "
                    f"{round(delay / 60)} min late at its next corridor stop.",
                )
            )

    def is_stalled(
        self,
        corridor_id: str,
        key: TripKey,
        trip: _Trip,
        gps: tuple[float | None, float | None, int],
    ) -> bool:
        cfg = self.cfg
        if self.as_of - gps[2] > cfg.septa_freshness_s:
            return False
        track = self.track.get(key, [])
        if len(track) < cfg.stalled_consecutive_polls:
            return False
        path = sum(_distance_m(a, b) for a, b in itertools.pairwise(track))
        if not path < cfg.stalled_displacement_m:
            return False
        start_sec, end_sec = trip.start - trip.origin, trip.end - trip.origin
        for _seq, stop_id, arr, dep in self.curated_stops(corridor_id, trip):
            if arr <= start_sec + 60 or dep >= end_sec - 60:
                stop = self.stops.get(stop_id)
                if (
                    stop
                    and _distance_m((gps[0], gps[1]), (stop[1], stop[2]))
                    <= cfg.terminal_exclusion_m
                ):
                    return False
        return True

    # -------------------------------------------------------- bunching

    def bunched_pairs(
        self, tu: _Poll, t: int, canceled: set[TripKey]
    ) -> dict[tuple[str, str, int | None, str, str], tuple[int, str, int, int]]:
        """(corridor, route, dir, t1, t2) -> (sched_arr_1, stop_id, gap_s, sched_headway_s),
        keeping the earliest shared non-terminal stop where the pair is bunched."""
        cfg = self.cfg
        by_stop: dict[tuple[str, str, int | None, str], list[tuple[int, str, int]]] = defaultdict(
            list
        )
        terminal: dict[tuple[str, str], set[str]] = {}
        for (
            corridor_id,
            route_id,
            direction_id,
            trip_id,
            start_date,
            stop_id,
            _seq,
            arr_sec,
            predicted,
        ) in self.stu_rows[tu.poll_id]:
            trip = self.schedule.resolve(trip_id, start_date, t)
            if not isinstance(trip, _Trip) or (trip.trip_id, trip.service_date) in canceled:
                continue
            tkey = (corridor_id, trip_id)
            if tkey not in terminal:
                start_sec, end_sec = trip.start - trip.origin, trip.end - trip.origin
                terminal[tkey] = {
                    sid
                    for _s, sid, arr, dep in self.curated_stops(corridor_id, trip)
                    if arr <= start_sec + 60 or dep >= end_sec - 60
                }
            if stop_id in terminal[tkey]:
                continue
            by_stop[(corridor_id, route_id, direction_id, stop_id)].append(
                (trip.origin + arr_sec, trip_id, predicted)
            )
        pairs: dict[tuple[str, str, int | None, str, str], tuple[int, str, int, int]] = {}
        for (corridor_id, route_id, direction_id, stop_id), arrivals in sorted(
            by_stop.items(),
            key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] if kv[0][2] is not None else -1, kv[0][3]),
        ):
            arrivals.sort()
            for (s1, t1, p1), (s2, t2, p2) in itertools.pairwise(arrivals):
                if t1 == t2:
                    continue
                headway = s2 - s1
                if not 0 < headway <= cfg.bunching_max_scheduled_headway_s:
                    continue
                if max(p1, p2) < t - 60:
                    continue
                gap = abs(p2 - p1)
                threshold = (
                    max(cfg.bunching_min_gap_s, cfg.bunching_headway_ratio * headway)
                    if headway > cfg.bunching_min_gap_s
                    else cfg.bunching_headway_ratio * headway
                )
                if gap >= threshold:
                    continue
                k = (corridor_id, route_id, direction_id, t1, t2)
                if k not in pairs or (s1, stop_id) < pairs[k][:2]:
                    pairs[k] = (s1, stop_id, gap, headway)
        return pairs

    def record_bunching(self, tu: _Poll, t: int, canceled: set[TripKey]) -> None:
        for k, (_s1, stop_id, _gap, _hw) in self.bunched_pairs(tu, t, canceled).items():
            self.bunch_seen.setdefault(k, (t, stop_id))

    def bunching(self, tu: _Poll) -> None:
        canceled = self.current.canceled if self.current is not None else set()
        for (corridor_id, route_id, _dir, t1, t2), (_s1, stop_id, gap, headway) in sorted(
            self.bunched_pairs(tu, self.as_of, canceled).items(),
            key=lambda kv: (kv[0][0], kv[0][1], kv[0][3], kv[0][4]),
        ):
            stop = self.stops.get(stop_id)
            self.emit(
                EvidenceRecord(
                    evidence_id=f"EV-BUNCH-{corridor_id}-{t1}-{t2}",
                    kind="bunching",
                    severity="medium",
                    corridor_id=corridor_id,
                    route_id=route_id,
                    trip_id=t2,
                    stop_id=stop_id,
                    lat=stop[1] if stop else None,
                    lon=stop[2] if stop else None,
                    metric_value=gap,
                    metric_unit="seconds",
                    summary=f"Route {route_id} trips {t1} and {t2} are predicted {gap} s apart at "
                    f"{stop[0] if stop else stop_id} against a {round(headway / 60)} min scheduled headway.",
                )
            )

    # -------------------------------------------------------- Indego

    def indego(self) -> dict[tuple[str, SeriesKind], tuple[StationForecast, Severity]]:
        cfg = self.cfg
        as_of = self.as_of
        series: dict[str, list[tuple[int, int, int, bool, bool]]] = defaultdict(list)
        seen: set[tuple[str, int]] = set()
        for station_id, last_reported, bikes, docks, renting, returning in self.q(
            "SELECT station_id, last_reported, num_bikes_available, num_docks_available, "
            "is_renting, is_returning FROM station_status WHERE received_at <= ? "
            "AND last_reported >= ? AND last_reported <= ? "
            "ORDER BY station_id, last_reported, received_at",
            [as_of, as_of - cfg.indego_window_s, as_of],
        ):
            if (station_id, last_reported) in seen:
                continue
            seen.add((station_id, last_reported))
            series[station_id].append((last_reported, bikes, docks, renting, returning))

        adjacent = sorted({s for pairs in self.adjacency.values() for _d, s in pairs})
        forecasts: dict[tuple[str, SeriesKind], tuple[StationForecast, Severity]] = {}
        for station_id in adjacent:
            rows = series.get(station_id)
            if not rows:
                continue
            latest = rows[-1]
            info = self.stations.get(station_id)
            capacity = info[3] if info and info[3] > 0 else latest[1] + latest[2]
            if capacity <= 0:
                continue
            for kind, idx, flag in (("bikes", 1, 3), ("docks", 2, 4)):
                if not latest[flag]:
                    continue
                fc = forecast_station_series(
                    station_id,
                    kind,
                    [(r[0], r[idx]) for r in rows if r[flag]],
                    as_of=as_of,
                    effective_capacity=capacity,
                    config=cfg,
                )
                if fc is None or fc.slope_per_s >= 0 or fc.delta > -cfg.indego_min_delta:
                    continue
                severity = _dock_severity(fc.projected_value, capacity)
                if severity is not None:
                    forecasts[(station_id, kind)] = (fc, severity)

        station_corridors: dict[str, set[str]] = defaultdict(set)
        for (corridor_id, _stop), pairs in self.adjacency.items():
            for _d, station_id in pairs:
                station_corridors[station_id].add(corridor_id)
        for (station_id, kind), (fc, severity) in sorted(forecasts.items()):
            name, lat, lon, _cap = self.stations.get(station_id, (station_id, None, None, 0))
            for corridor_id in sorted(station_corridors[station_id]):
                if kind == "bikes":
                    ev_kind, code, noun = "dock_starvation", "STARV", "bikes"
                else:
                    ev_kind, code, noun = "dock_overflow", "OVERFLOW", "open docks"
                self.emit(
                    EvidenceRecord(
                        evidence_id=f"EV-{code}-{corridor_id}-{station_id}",
                        kind=ev_kind,
                        severity=severity,
                        corridor_id=corridor_id,
                        station_id=station_id,
                        lat=lat,
                        lon=lon,
                        metric_value=fc.projected_value,
                        metric_unit=noun.replace("open ", ""),
                        summary=f"{name}: {fc.current_value} {noun} now, projected "
                        f"{fc.projected_value:.1f} of {fc.effective_capacity} in 15 min.",
                    )
                )
        return forecasts

    # -------------------------------------------------------- linkage

    def linkage(
        self, forecasts: dict[tuple[str, SeriesKind], tuple[StationForecast, Severity]]
    ) -> None:
        cfg = self.cfg
        gaps: list[_GhostGap] = []
        for trip, gap_start, _confirmed in self.ghost_gaps:
            if not self.ghost_gates_ok(trip.route_id):
                continue
            for corridor_id in self.route_corridors.get(trip.route_id, ()):
                stops = tuple(s[1] for s in self.curated_stops(corridor_id, trip))
                gaps.append(
                    _GhostGap(
                        corridor_id,
                        trip.route_id,
                        trip.trip_id,
                        trip.trip_id,
                        (trip.trip_id,),
                        gap_start,
                        stops,
                    )
                )
        for (corridor_id, route_id, _dir, t1, t2), (first_t, stop_id) in sorted(
            self.bunch_seen.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][3], kv[0][4])
        ):
            gaps.append(
                _GhostGap(corridor_id, route_id, f"{t1}-{t2}", t2, (t1, t2), first_t, (stop_id,))
            )

        best: dict[tuple[str, str, str], tuple[tuple[Any, ...], EvidenceRecord]] = {}
        for gap in gaps:
            nearest: dict[str, tuple[float, str]] = {}
            for stop_id in gap.stop_ids:
                for dist, station_id in self.adjacency.get((gap.corridor_id, stop_id), ()):
                    if station_id not in nearest or (dist, stop_id) < nearest[station_id]:
                        nearest[station_id] = (dist, stop_id)
            for station_id, (dist, stop_id) in sorted(nearest.items()):
                for kind in ("bikes", "docks"):
                    hit = forecasts.get((station_id, kind))
                    if hit is None:
                        continue
                    fc, severity = hit
                    if fc.onset_ts is None:
                        continue
                    lag = fc.onset_ts - gap.gap_start_ts
                    if not cfg.linkage_min_lag_s <= lag <= cfg.linkage_max_lag_s:
                        continue
                    k = (gap.corridor_id, station_id, gap.trip_key)
                    if k in best:
                        continue
                    name, lat, lon, _cap = self.stations.get(
                        station_id, (station_id, None, None, 0)
                    )
                    what = "Bike" if kind == "bikes" else "Dock"
                    trips = (
                        f"trips {'/'.join(gap.trip_ids)}"
                        if len(gap.trip_ids) > 1
                        else f"trip {gap.trip_id}"
                    )
                    record = EvidenceRecord(
                        evidence_id=f"EV-LINK-{gap.corridor_id}-{gap.trip_key}-{station_id}",
                        kind="coincident_pressure",
                        severity=severity,
                        corridor_id=gap.corridor_id,
                        route_id=gap.route_id,
                        trip_id=gap.trip_id,
                        stop_id=stop_id,
                        station_id=station_id,
                        lat=lat,
                        lon=lon,
                        metric_value=lag,
                        metric_unit="seconds",
                        relationship="associated_with",
                        summary=f"{what} availability fell during the same service gap on Route "
                        f"{gap.route_id} ({trips}) near {name}.",
                    )
                    rank = (_SEVERITY_RANK[severity], lag, dist, station_id, gap.trip_key)
                    best[k] = (rank, record)

        per_corridor: dict[str, list[tuple[tuple[Any, ...], EvidenceRecord]]] = defaultdict(list)
        for (corridor_id, _s, _t), item in best.items():
            per_corridor[corridor_id].append(item)
        for corridor_id in sorted(per_corridor):
            for _rank, record in sorted(per_corridor[corridor_id], key=lambda x: x[0])[:5]:
                self.emit(record)

    # -------------------------------------------------------- frame

    def run(self) -> CorridorFrame:
        core_ready, linkage_ready = self.readiness()
        health = self.feeds()
        self.load_static()
        self.load_rt()
        latest = {p.feed: p for p in self.polls}
        self.walk()
        self.gates(latest.get("vehicles"))
        self.current: _Observed | None = None
        if self.septa_healthy:
            tu = latest["trip_updates"]
            self.current = self.observe(latest["vehicles"], tu, self.as_of)
            self.bus()
            self.lateness(tu)
            self.bunching(tu)
        forecasts = self.indego() if self.indego_healthy else {}
        if self.septa_healthy and self.indego_healthy:
            self.linkage(forecasts)

        evidence = sorted(
            self.evidence.values(),
            key=lambda e: (_SEVERITY_RANK[e.severity], e.kind, e.corridor_id, e.evidence_id),
        )
        return CorridorFrame(
            frame_id=f"{self.recording_id}:{self.as_of}",
            recording_id=self.recording_id,
            as_of=self.as_of,
            core_ready=core_ready,
            linkage_ready=linkage_ready,
            feed_health=health,
            gate_status=dict(sorted(self.gate.items())),
            corridor_ids=self.corridor_ids,
            evidence=evidence,
        )


def compute_frame(
    con: duckdb.DuckDBPyConnection,
    as_of: int,
    *,
    recording_id: str = "live",
    config: DetectionConfig = DETECTION_CONFIG,
) -> CorridorFrame:
    """Every detector, gated by feed health, evaluated at `as_of` from committed rows only."""
    return _Detector(con, as_of, recording_id, config).run()
