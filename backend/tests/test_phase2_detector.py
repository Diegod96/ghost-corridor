"""Phase 2 detector: tick closure, the three gates, service dates, detectors, eval, and fixture.

Fully offline: every scenario is a small synthetic DuckDB world built by `_World`, the
committed fixtures/rush-hour-phl bundle, or injected fetchers for `run_tick`.
"""

import asyncio
import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest
from google.transit import gtfs_realtime_pb2 as rt

from app.config import DETECTION_CONFIG
from app.corridors import CURATED_ROUTE_IDS
from app.db import (
    DatabaseWorker,
    export_tables_to_parquet,
    load_tables_from_parquet,
    open_connection,
)
from app.detector import _Detector, active_service_ids, compute_frame, service_day_origin_epoch
from app.feeds import FeedFetchOutcome
from app.schemas import CorridorFrame, EvidenceKind, FeedName, RecordingManifest
from app.tick import FeedFetcher, run_tick
from scripts.eval_forecast import (
    AlertMetrics,
    ForecastEvalReport,
    SeriesEvalResult,
    evaluate_connection,
    evaluate_fixture_dir,
    main,
)

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "rush-hour-phl"
TZ = ZoneInfo(DETECTION_CONFIG.timezone)
DAY = date(2026, 12, 7)  # a Monday, no DST nearby

# Synthetic geography: three stops ~556 m apart, each Indego station ~22 m from its stop.
STOPS = {"S_A": (39.9500, -75.1600), "S_B": (39.9550, -75.1600), "S_C": (39.9600, -75.1600)}
STATIONS = {"ST_A": (39.9502, -75.1600, 20), "ST_B": (39.9552, -75.1600, 20)}
ROUTES = (  # route_id, short name, route_type
    ("R1", "1", 3),
    ("R2", "2", 3),
    ("R3", "3", 3),
    ("R9", "9", 3),
    ("G1", "G1", 0),
    ("T15", "15", 0),
)
MID = (39.9400, -75.1700)  # a GPS position far from every stop


def hms(h: int, m: int = 0, s: int = 0) -> int:
    """GTFS seconds since the service-day origin; hours may exceed 24."""
    return h * 3600 + m * 60 + s


def _local(d: date, h: int, m: int = 0) -> int:
    return int(datetime(d.year, d.month, d.day, h, m, tzinfo=TZ).timestamp())


# --- synthetic world builder ------------------------------------------------------------------


class _World:
    """Static schedule + per-tick SEPTA/Indego rows written straight into an in-memory DB.

    Polls mirror run_tick: poll_id `<tick_id>:<feed>`, rows stamped received_at = completed_at.
    """

    def __init__(
        self,
        service_date: date = DAY,
        *,
        con: duckdb.DuckDBPyConnection | None = None,
        calendars: Sequence[tuple[str, str]] = (("ALL", "1111111"),),
        exceptions: Sequence[tuple[str, str, int]] = (),
    ) -> None:
        self.con = con if con is not None else open_connection(threads=1)
        self.day = service_date
        self.ymd = service_date.strftime("%Y%m%d")
        self.origin = service_day_origin_epoch(service_date, TZ)
        self.route_of: dict[str, str] = {}
        for service_id, days in calendars:
            self._insert("calendar", [(service_id, *map(int, days), "20260101", "20271231")])
        self._insert("calendar_dates", list(exceptions))
        self._insert("routes", [(r, short, f"Route {r}", rt_) for r, short, rt_ in ROUTES])
        self._insert("stops", [(s, f"Stop {s}", lat, lon) for s, (lat, lon) in STOPS.items()])
        self._insert(
            "station_information",
            [(s, f"Station {s}", lat, lon, cap) for s, (lat, lon, cap) in STATIONS.items()],
        )
        self._insert(
            "stop_station_adjacency", [("syn", "S_A", "ST_A", 22.0), ("syn", "S_B", "ST_B", 22.0)]
        )

    def _insert(self, table: str, rows: Sequence[Sequence[object]]) -> None:
        if rows:
            marks = ", ".join("?" * len(rows[0]))
            self.con.executemany(f"INSERT INTO {table} VALUES ({marks})", [list(r) for r in rows])

    def _insert_dicts(self, table: str, rows: Iterable[Mapping[str, object]]) -> None:
        for row in rows:
            cols = ", ".join(row)
            marks = ", ".join("?" * len(row))
            self.con.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values()))

    def t(self, h: int, m: int = 0, s: int = 0) -> int:
        return self.origin + hms(h, m, s)

    def trip(
        self,
        trip_id: str,
        route: str = "R1",
        *,
        start: int = hms(7),
        end: int = hms(10),
        service: str = "ALL",
        block: str | None = None,
        stops: Sequence[tuple[str, int]] = (),
    ) -> None:
        self.route_of[trip_id] = route
        self._insert("trip_spans", [(trip_id, service, route, 0, block, start, end)])
        self._insert(
            "curated_stop_times",
            [("syn", trip_id, route, 0, s, i, sec, sec) for i, (s, sec) in enumerate(stops, 1)],
        )

    def stu(
        self, trip_id: str, stop_id: str, arrival: int, start_date: str | None = None
    ) -> dict[str, object]:
        return {
            "trip_id": trip_id,
            "route_id": self.route_of.get(trip_id),
            "start_date": start_date or self.ymd,
            "stop_id": stop_id,
            "arrival_time": arrival,
            "schedule_relationship": "SCHEDULED",
        }

    def tick(
        self,
        t: int,
        *,
        gps: Mapping[str, tuple[float, float]] | None = None,
        predicted: Iterable[str] = (),
        canceled: Iterable[str] = (),
        stus: Iterable[Mapping[str, object]] = (),
        vehicles: Iterable[Mapping[str, object]] = (),
        trip_updates: Iterable[Mapping[str, object]] = (),
        stations: Sequence[tuple[str, int, int, int]] | None = None,
        v_header: int | None = None,
        tu_header: int | None = None,
        v_ok: bool = True,
        tu_ok: bool = True,
        ss_ok: bool = True,
        ss_header: int | None = None,
        ss_stamp_max: bool = True,
        septa: bool = True,
        v_lead: int = 0,
    ) -> None:
        """`v_lead` > 0 makes the vehicles poll complete that many seconds before the others."""
        tick_id = f"t{t}"
        stamp = {"tick_id": tick_id, "received_at": t}
        self._insert("ticks", [(tick_id, t)])

        def poll(
            feed: str, ok: bool, header: int | None, max_ts: int | None, n: int, done: int = t
        ) -> None:
            self._insert(
                "polls",
                [
                    (
                        f"{tick_id}:{feed}",
                        tick_id,
                        feed,
                        done - 1,
                        done,
                        header if ok else None,
                        max_ts if ok else None,
                        200 if ok else None,
                        ok,
                        None if ok else "timeout",
                        n if ok else 0,
                    )
                ],
            )

        if septa:
            vh = t - 5 if v_header is None else v_header
            th = t - 5 if tu_header is None else tu_header
            vp: list[dict[str, object]] = [
                {
                    "vehicle_id": f"v-{trip_id}",
                    "trip_id": trip_id,
                    "route_id": self.route_of[trip_id],
                    "start_date": self.ymd,
                    "lat": lat,
                    "lon": lon,
                    "vehicle_ts": vh,
                }
                for trip_id, (lat, lon) in (gps or {}).items()
            ]
            vp += [{"vehicle_ts": vh, "lat": MID[0], "lon": MID[1], **v} for v in vehicles]
            tus: list[dict[str, object]] = [
                {
                    "trip_id": trip_id,
                    "route_id": self.route_of[trip_id],
                    "start_date": self.ymd,
                    "schedule_relationship": rel,
                    "vehicle_id": f"v-{trip_id}",
                    "trip_ts": th,
                }
                for rel, ids in (("SCHEDULED", predicted), ("CANCELED", canceled))
                for trip_id in ids
            ]
            tus += [{"trip_ts": th, **u} for u in trip_updates]
            stu_rows = list(stus)
            poll("vehicles", v_ok, vh, vh if vp else None, len(vp), done=t - v_lead)
            poll("trip_updates", tu_ok, th, th if tus else None, len(tus))
            if v_ok:
                self._insert_dicts(
                    "vehicle_positions",
                    (
                        {**stamp, "received_at": t - v_lead, "poll_id": f"{tick_id}:vehicles", **v}
                        for v in vp
                    ),
                )
            if tu_ok:
                tu_poll = {**stamp, "poll_id": f"{tick_id}:trip_updates"}
                self._insert_dicts("trip_updates", ({**tu_poll, **u} for u in tus))
                self._insert_dicts("stop_time_updates", ({**tu_poll, **u} for u in stu_rows))

        if stations is not None:
            max_lr = max((s[1] for s in stations), default=None)
            poll(
                "station_status",
                ss_ok,
                t if ss_header is None else ss_header,
                max_lr if ss_stamp_max else None,
                len(stations),
            )
            if ss_ok:
                self._insert(
                    "station_status",
                    [
                        (
                            tick_id,
                            f"{tick_id}:station_status",
                            t,
                            sid,
                            bikes,
                            docks,
                            bikes,
                            0,
                            True,
                            True,
                            True,
                            last_reported,
                        )
                        for sid, last_reported, bikes, docks in stations
                    ],
                )

    def frame(self, as_of: int) -> CorridorFrame:
        return compute_frame(self.con, as_of)


def _ids(frame: CorridorFrame, kind: EvidenceKind, attr: str = "trip_id") -> set[str]:
    return {getattr(e, attr) for e in frame.evidence if e.kind == kind}


def _one(frame: CorridorFrame, kind: EvidenceKind, trip_id: str):
    (record,) = [e for e in frame.evidence if e.kind == kind and e.trip_id == trip_id]
    return record


# --- 1. Tick closure and live-vs-replay parity ------------------------------------------------


def _vehicles_pb(ts: int, ymd: str, trips: Sequence[str]) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = ts
    for trip_id in trips:
        v = feed.entity.add(id=trip_id).vehicle
        v.trip.trip_id, v.trip.route_id, v.trip.start_date = trip_id, "R1", ymd
        v.position.latitude, v.position.longitude = MID
        v.timestamp = ts
        v.vehicle.id = f"v-{trip_id}"
    return feed.SerializeToString()


def _trip_updates_pb(ts: int, ymd: str, scheduled: str, canceled: str) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = ts
    for trip_id, rel in (
        (scheduled, rt.TripDescriptor.SCHEDULED),
        (canceled, rt.TripDescriptor.CANCELED),
    ):
        tu = feed.entity.add(id=trip_id).trip_update
        tu.trip.trip_id, tu.trip.route_id, tu.trip.start_date = trip_id, "R1", ymd
        tu.trip.schedule_relationship = rel
        tu.timestamp = ts
    return feed.SerializeToString()


def _station_status_json(last_updated: int, last_reported: int) -> bytes:
    station = {
        "station_id": "ST_A",
        "num_bikes_available": 9,
        "num_docks_available": 11,
        "is_installed": True,
        "is_renting": True,
        "is_returning": True,
        "last_reported": last_reported,
        "num_bikes_available_types": {"classic": 9, "electric": 0},
    }
    return json.dumps({"last_updated": last_updated, "data": {"stations": [station]}}).encode()


def test_tick_closure_and_live_replay_parity(tmp_path: Path):
    t_base = _local(DAY, 8)
    ymd = DAY.strftime("%Y%m%d")
    tcl = t_base + 10
    late_completed = False

    def seed(con: duckdb.DuckDBPyConnection) -> None:
        w = _World(con=con)
        w.trip("OK1")
        w.trip("CXL")

    async def vehicles() -> FeedFetchOutcome:
        payload = _vehicles_pb(t_base - 5, ymd, ["OK1"])
        return FeedFetchOutcome("vehicles", t_base, t_base + 1, 200, True, None, payload)

    async def trip_updates() -> FeedFetchOutcome:
        payload = _trip_updates_pb(t_base - 4, ymd, "OK1", "CXL")
        return FeedFetchOutcome("trip_updates", t_base, t_base + 2, 200, True, None, payload)

    async def station_status_times_out() -> FeedFetchOutcome:
        nonlocal late_completed
        await asyncio.sleep(0.3)
        late_completed = True
        payload = _station_status_json(t_base + 5, t_base)
        return FeedFetchOutcome("station_status", t_base, t_base + 9, 200, True, None, payload)

    async def later_station_status() -> FeedFetchOutcome:
        payload = _station_status_json(t_base + 60, t_base + 50)
        return FeedFetchOutcome(
            "station_status", t_base + 60, t_base + 61, 200, True, None, payload
        )

    first: dict[FeedName, FeedFetcher] = {
        "vehicles": vehicles,
        "trip_updates": trip_updates,
        "station_status": station_status_times_out,
    }
    later: dict[FeedName, FeedFetcher] = {**first, "station_status": later_station_status}

    def live_json(db: DatabaseWorker, as_of: int) -> str:
        return db.run_sync(lambda con: compute_frame(con, as_of).model_dump_json())

    async def scenario(db: DatabaseWorker):
        result = await run_tick(
            db, fetchers=first, timeout_s=0.05, clock=lambda: float(tcl), tick_id="tick-closure"
        )
        await asyncio.sleep(0.35)  # the timed-out fetch would have finished by now
        return result

    with DatabaseWorker() as db:
        db.run_sync(seed)
        result = asyncio.run(scenario(db))
        assert result.tick_closed_at == tcl
        by_feed = {p.feed: p for p in result.polls}
        assert by_feed["vehicles"].completed_at == t_base + 1
        assert by_feed["trip_updates"].completed_at == t_base + 2
        assert (by_feed["station_status"].ok, by_feed["station_status"].error_code) == (
            False,
            "timeout",
        )
        assert by_feed["station_status"].completed_at == tcl
        assert not late_completed
        before = live_json(db, tcl)

        # A later tick commits a fresh station_status response after tick_closed_at.
        asyncio.run(
            run_tick(
                db,
                fetchers=later,
                timeout_s=1.0,
                clock=lambda: float(tcl + 60),
                tick_id="tick-later",
            )
        )
        assert live_json(db, tcl) == before  # late response excluded at tick_closed_at

        frame = CorridorFrame.model_validate_json(before)
        assert frame.feed_health["vehicles"].status == "healthy"
        assert frame.feed_health["trip_updates"].status == "healthy"
        ss = frame.feed_health["station_status"]
        assert (ss.status, ss.error_code, ss.last_completed_at) == ("degraded", "timeout", tcl)
        assert frame.gate_status["septa_feeds"] == "healthy"
        assert frame.gate_status["indego_feed"] == "degraded"
        assert _ids(frame, "canceled") == {"CXL"}
        later_frame = CorridorFrame.model_validate_json(live_json(db, tcl + 60))
        assert later_frame.feed_health["station_status"].status == "healthy"

        db.run_sync(lambda con: export_tables_to_parquet(con, tmp_path))
        replay = open_connection(threads=1)
        load_tables_from_parquet(replay, tmp_path)
        for as_of in (tcl, tcl + 60):
            assert compute_frame(replay, as_of).model_dump_json() == live_json(db, as_of)


@pytest.mark.parametrize("v_lead", [0, 1, 2])
def test_feed_completion_order_within_a_tick_is_irrelevant(v_lead: int):
    """Feeds finish in any order inside a tick; a vehicles poll that lands 1-2 s before its
    trip_updates poll must still pair with it (the run_tick scenario above has v=+1, tu=+2)."""
    w = _World()
    w.trip("GHOST")
    w.trip("OK1")
    w.trip("CXL", "R2")  # keeps R1 at 2 scheduled trips so its coverage gate stays ok
    for i in range(5):
        w.tick(w.t(8, i), gps={"OK1": MID}, predicted=["OK1"], canceled=["CXL"], v_lead=v_lead)
    frame = w.frame(w.t(8, 4))
    assert frame.gate_status["septa_feeds"] == "healthy"
    assert _ids(frame, "canceled") == {"CXL"}
    assert _ids(frame, "suspected_ghost") == {"GHOST"}


# --- 2. Gate 1: feed freshness, duplicate polls, pause and reset ------------------------------


def _ghost_world() -> _World:
    w = _World()
    w.trip("GHOST")
    w.trip("OK1")
    return w


def _septa_tick(
    w: _World,
    t: int,
    *,
    v_header: int | None = None,
    tu_header: int | None = None,
    v_ok: bool = True,
    tu_ok: bool = True,
    stations: Sequence[tuple[str, int, int, int]] | None = None,
) -> None:
    w.tick(
        t,
        gps={"OK1": MID},
        predicted=["OK1"],
        v_header=v_header,
        tu_header=tu_header,
        v_ok=v_ok,
        tu_ok=tu_ok,
        stations=stations,
    )


def test_gate1_duplicate_polls_are_neutral_and_keep_the_streak():
    w = _ghost_world()
    t0 = w.t(8)
    for i in range(3):
        _septa_tick(w, t0 + 60 * i)
    assert "GHOST" not in _ids(w.frame(t0 + 120), "suspected_ghost")  # streak 3

    frozen = t0 + 120 - 5
    for t in (t0 + 180, t0 + 240):  # header_ts == previous healthy header, age <= 180 s
        _septa_tick(w, t, v_header=frozen)
        frame = w.frame(t)
        assert frame.gate_status["septa_feeds"] == "healthy"
        assert "GHOST" not in _ids(frame, "suspected_ghost")

    _septa_tick(w, t0 + 300)  # one more advancing poll: 3 + 1 = 4
    ghost = _one(w.frame(t0 + 300), "suspected_ghost", "GHOST")
    assert ghost.metric_value == 300  # streak started at t0: preserved, not reset


def test_gate1_frozen_septa_pauses_ghost_while_indego_keeps_detecting():
    w = _ghost_world()
    t0 = w.t(8)

    def bikes(i: int) -> list[tuple[str, int, int, int]]:
        return [("ST_A", t0 + 60 * i, 15 - 2 * i, 5 + 2 * i)]

    for i in range(3):
        _septa_tick(w, t0 + 60 * i, stations=bikes(i))
    frozen = t0 + 120 - 5
    for i in range(3, 7):  # +180, +240 duplicates; +300, +360 stale (> 180 s)
        _septa_tick(w, t0 + 60 * i, v_header=frozen, tu_header=frozen, stations=bikes(i))

    frame = w.frame(t0 + 360)
    assert frame.gate_status["septa_feeds"] == "degraded"
    assert frame.gate_status["indego_feed"] == "healthy"
    assert frame.feed_health["vehicles"].error_code == "stale"
    assert "GHOST" not in _ids(frame, "suspected_ghost")
    assert _ids(frame, "dock_starvation", "station_id") == {"ST_A"}

    _septa_tick(w, t0 + 420, stations=bikes(7))  # 120 s degraded: paused, not reset
    assert "GHOST" in _ids(w.frame(t0 + 420), "suspected_ghost")


@pytest.mark.parametrize(
    ("degraded_until", "fires_on_recovery_poll"),
    [(420, 1), (480, 4)],  # degraded 300 s (pause) vs 360 s (> degraded_reset_s: reset)
)
def test_gate1_degraded_over_300s_resets_streak(degraded_until: int, fires_on_recovery_poll: int):
    w = _ghost_world()
    t0 = w.t(8)
    for i in range(3):
        _septa_tick(w, t0 + 60 * i)
    for off in range(180, degraded_until + 1, 60):
        _septa_tick(w, t0 + off, v_ok=False, tu_ok=False)
        assert w.frame(t0 + off).gate_status["septa_feeds"] == "degraded"

    for n in range(1, 5):
        t = t0 + degraded_until + 60 * n
        _septa_tick(w, t)
        assert ("GHOST" in _ids(w.frame(t), "suspected_ghost")) == (n >= fires_on_recovery_poll)


@pytest.mark.parametrize("stamp_max", [True, False])
def test_indego_freshness_uses_max_last_reported(stamp_max: bool):
    w = _World()
    t = w.t(8)
    # Fresh header (last_updated) but every last_reported is > 300 s old.
    w.tick(
        t,
        septa=False,
        ss_header=t,
        ss_stamp_max=stamp_max,
        stations=[("ST_A", t - 420, 5, 15), ("ST_B", t - 400, 5, 15)],
    )
    ss = w.frame(t).feed_health["station_status"]
    assert (ss.status, ss.last_header_ts, ss.age_s, ss.error_code) == (
        "degraded",
        t - 400,
        400,
        "stale",
    )
    assert w.frame(t).gate_status["indego_feed"] == "degraded"

    w.tick(t + 60, septa=False, ss_stamp_max=stamp_max, stations=[("ST_A", t + 30, 5, 15)])
    assert w.frame(t + 60).feed_health["station_status"].status == "healthy"


# --- 3. received_at <= as_of: no lookahead ----------------------------------------------------


def _late_world(until_minute: int) -> _World:
    w = _World()
    stops = [("S_A", hms(7, 50)), ("S_B", hms(8, 10)), ("S_C", hms(8, 40))]
    w.trip("LATE1", start=hms(7, 50), end=hms(8, 40), stops=stops)
    scheduled = w.t(8, 10)
    for i, minute in enumerate(range(5, until_minute + 1)):
        t = w.t(8, minute)
        # Polls before 08:20 predict 08:25 (+900 s); from 08:20 the correction says 08:12.
        arrival = scheduled + (900 if minute < 20 else 120)
        w.tick(
            t,
            gps={"LATE1": (MID[0] + 0.001 * i, MID[1])},  # moving ~111 m per poll
            predicted=["LATE1"],
            stus=[w.stu("LATE1", "S_B", arrival)],
        )
    return w


def test_received_at_lookahead_exclusion():
    w = _late_world(21)
    at_0815 = w.frame(w.t(8, 15))
    late = _one(at_0815, "late", "LATE1")
    assert (late.metric_value, late.stop_id) == (900, "S_B")
    assert not _ids(at_0815, "stalled")

    at_0821 = w.frame(w.t(8, 21))
    assert "LATE1" not in _ids(at_0821, "late") | _ids(at_0821, "stalled")

    # The 08:15 frame is identical to one computed before any later row existed.
    truncated = _late_world(15)
    assert at_0815.model_dump_json() == truncated.frame(truncated.t(8, 15)).model_dump_json()


# --- 4. Direct jump at firstSelectableAsOf and the exact 30-minute pre-roll row ---------------


def _linkage_world() -> tuple[_World, list[int]]:
    w = _World()
    w.trip("GHOST4", stops=[("S_A", hms(7)), ("S_B", hms(8, 30)), ("S_C", hms(10))])
    w.trip("OK1")
    first_selectable = w.t(8, 30)
    ticks = [first_selectable - 1800 + 60 * i for i in range(31)]
    for t in ticks:
        missing = t <= first_selectable - 1620  # 4 polls: T-1800 .. T-1620
        on_road = {"OK1": MID} | ({} if missing else {"GHOST4": MID})
        # ST_A flat at 15 through T-720, then drains 1 bike/min from T-660 to 3 at T.
        drained = max(0, (t - (first_selectable - 720)) // 60)
        w.tick(
            t,
            gps=on_road,
            predicted=list(on_road),
            stations=[("ST_A", t, 15 - drained, 5 + drained)],
        )
    return w, ticks


def test_direct_jump_parity_and_exact_preroll_boundary():
    w, ticks = _linkage_world()
    first_selectable = ticks[-1]
    direct = w.frame(first_selectable).model_dump_json()
    for t in ticks[:-1]:
        w.frame(t)
    assert w.frame(first_selectable).model_dump_json() == direct

    frame = CorridorFrame.model_validate_json(direct)
    assert frame.core_ready and frame.linkage_ready
    (link,) = [e for e in frame.evidence if e.kind == "coincident_pressure"]
    assert (link.trip_id, link.station_id, link.stop_id) == ("GHOST4", "ST_A", "S_A")
    assert link.relationship == "associated_with"
    assert "Bike availability fell during the same service gap" in link.summary
    assert link.metric_value == 1140  # onset T-660 minus gap start T-1800
    assert "caused_by" not in direct

    boundary = f"t{first_selectable - 1800}"
    for table in (
        "ticks",
        "polls",
        "vehicle_positions",
        "trip_updates",
        "stop_time_updates",
        "station_status",
    ):
        w.con.execute(f"DELETE FROM {table} WHERE tick_id = ?", [boundary])
    trimmed = w.frame(first_selectable)
    assert not _ids(trimmed, "coincident_pressure")  # streak is now 3 < 4
    assert _ids(trimmed, "dock_starvation", "station_id") == {"ST_A"}


# --- 5. Service dates, DST, gates 2 and 3, warm-up, remaining detectors -----------------------


def test_post_midnight_trip_uses_yesterdays_service():
    w = _World(
        DAY,
        calendars=[("MON", "1000000"), ("STBY", "1000000")],
        exceptions=[("STBY", "20261207", 2)],
    )
    w.trip("NIGHT", service="MON", start=hms(24, 30), end=hms(25, 30))
    w.trip("NIGHT_OK", service="MON", start=hms(24), end=hms(26))
    w.trip("STBY_G", service="STBY", start=hms(24, 30), end=hms(25, 30))
    assert active_service_ids(w.con, DAY) == {"MON"}
    assert active_service_ids(w.con, DAY + timedelta(days=1)) == set()

    as_of = w.t(25)
    assert as_of == _local(date(2026, 12, 8), 1)
    for minute in range(56, 61):
        w.tick(w.t(24, minute), gps={"NIGHT_OK": MID})
    frame = w.frame(as_of)
    assert _ids(frame, "suspected_ghost") == {"NIGHT"}
    assert "STBY_G" not in {e.trip_id for e in frame.evidence}


@pytest.mark.parametrize("dst_day", [date(2026, 3, 8), date(2026, 11, 1)])
def test_dst_service_day_origin_and_frame(dst_day: date):
    origin = service_day_origin_epoch(dst_day, TZ)
    assert origin + 14 * 3600 == _local(dst_day, 14)
    midnight = _local(dst_day, 0)
    assert origin - midnight == (-3600 if dst_day.month == 3 else 3600)

    # A naive local-midnight origin would shift this trip by an hour and hide the ghost.
    w = _World(dst_day)
    w.trip("GHOST", start=hms(14), end=hms(15))
    w.trip("OK1", start=hms(14), end=hms(15))
    for minute in range(6, 11):
        w.tick(w.t(14, minute), gps={"OK1": MID})
    assert w.t(14, 10) == _local(dst_day, 14, 10)
    assert _ids(w.frame(w.t(14, 10)), "suspected_ghost") == {"GHOST"}


def test_next_day_unassigned_trip_update_is_ignored_today():
    w = _World()
    stops = [("S_A", hms(7)), ("S_B", hms(8, 10)), ("S_C", hms(10))]
    w.trip("TODAY_C")
    w.trip("TODAY_L", stops=stops)
    tomorrow = (DAY + timedelta(days=1)).strftime("%Y%m%d")
    tomorrow_s_b = service_day_origin_epoch(DAY + timedelta(days=1), TZ) + hms(8, 10)
    unassigned = {"vehicle_id": None, "start_date": tomorrow, "route_id": "R1"}
    for i in range(5):
        t = w.t(8, i)
        w.tick(
            t,
            gps={"TODAY_C": MID, "TODAY_L": (MID[0] + 0.001 * i, MID[1])},
            trip_updates=[
                {"trip_id": "TODAY_C", "schedule_relationship": "CANCELED", **unassigned},
                {"trip_id": "TODAY_L", "schedule_relationship": "SCHEDULED", **unassigned},
            ],
            stus=[w.stu("TODAY_L", "S_B", tomorrow_s_b + 1200, start_date=tomorrow)],
        )
    frame = w.frame(w.t(8, 4))
    assert frame.gate_status["septa_feeds"] == "healthy"
    assert not {e.trip_id for e in frame.evidence} & {"TODAY_C", "TODAY_L"}
    assert "service_date_ambiguity" not in frame.gate_status


@pytest.mark.parametrize("explicit_start_date", [False, True])
def test_ambiguous_service_date_is_surfaced_not_guessed(explicit_start_date: bool):
    w = _World()
    w.trip("AMB", start=hms(5), end=hms(27))  # yesterday's and today's instances overlap at 04:00
    w.trip("OK1", start=hms(3), end=hms(6))
    start_date = w.ymd if explicit_start_date else None
    for minute in range(56, 61):
        w.tick(
            w.t(3, minute),
            gps={"OK1": MID},
            vehicles=[
                {
                    "vehicle_id": "v-AMB",
                    "trip_id": "AMB",
                    "route_id": "R1",
                    "start_date": start_date,
                }
            ],
            trip_updates=[
                {
                    "trip_id": "AMB",
                    "route_id": "R1",
                    "start_date": start_date,
                    "schedule_relationship": "CANCELED",
                }
            ],
        )
    frame = w.frame(w.t(4))
    if explicit_start_date:
        assert "service_date_ambiguity" not in frame.gate_status
        assert _ids(frame, "canceled") == {"AMB"}
    else:
        assert frame.gate_status["service_date_ambiguity"] == "ambiguous_service_date"
        assert "AMB" not in {e.trip_id for e in frame.evidence}


def test_gate2_no_assigned_vehicles_suppresses_ghosts():
    w = _ghost_world()
    for i in range(5):
        w.tick(w.t(8, i), vehicles=[{"vehicle_id": "v-free", "trip_id": None, "route_id": "R1"}])
    frame = w.frame(w.t(8, 4))
    assert frame.gate_status["static_match"] == "no_assigned_vehicles"
    assert "static_match_rate" not in frame.gate_status
    assert not _ids(frame, "suspected_ghost")


@pytest.mark.parametrize(
    ("known", "unknown", "status", "rate", "ghost"),
    [
        (1, 0, "ok", "1.0000", True),
        (4, 1, "ok", "0.8000", True),
        (1, 2, "schedule_mismatch", "0.3333", False),
    ],
)
def test_gate2_static_match_rate(known: int, unknown: int, status: str, rate: str, ghost: bool):
    w = _World()
    w.trip("GHOST")
    ok_trips = [f"OK{i}" for i in range(1, known + 1)]
    for trip_id in ok_trips:
        w.trip(trip_id)
    strays = [
        {"vehicle_id": f"v-unk{i}", "trip_id": f"UNK{i}", "route_id": "R9"} for i in range(unknown)
    ]
    for i in range(5):
        w.tick(w.t(8, i), gps=dict.fromkeys(ok_trips, MID), vehicles=strays)
    frame = w.frame(w.t(8, 4))
    assert (frame.gate_status["static_match"], frame.gate_status["static_match_rate"]) == (
        status,
        rate,
    )
    assert ("GHOST" in _ids(frame, "suspected_ghost")) is ghost


def test_gate3_route_dark_insufficient_coverage_and_g1():
    w = _World()
    for trip_id, route in (
        ("OK1", "R1"),
        ("GHOST1", "R1"),
        ("DARK", "R2"),
        ("COV1", "R3"),
        ("COV2", "R3"),
        ("COV3", "R3"),
        ("COV4", "R3"),
        ("COV5", "R3"),
        ("G1_OK", "G1"),
        ("G1_GHOST", "G1"),
        ("T15_OK", "T15"),
        ("T15_GHOST", "T15"),
    ):
        w.trip(trip_id, route)
    for i in range(5):
        w.tick(w.t(8, i), gps=dict.fromkeys(("OK1", "COV1", "G1_OK", "T15_OK"), MID))
    frame = w.frame(w.t(8, 4))
    assert frame.gate_status["static_match"] == "ok"
    assert frame.gate_status["route:R2"] == "route_dark"  # 0 fresh of 1 scheduled
    assert frame.gate_status["route:R3"] == "insufficient_coverage"  # 1 fresh < ceil(0.4 * 5)
    # R2/R3 ghosts suppressed; G1 (route_type 0) is a bus via extra_bus_route_names; T15 is not.
    assert _ids(frame, "suspected_ghost") == {"GHOST1", "G1_GHOST"}


def test_warmup_readiness_is_independent_of_feed_health():
    w = _World()
    t0 = w.t(8)
    assert w.frame(t0).gate_status["warmup"] == "warming_up"  # no ticks yet
    for i in range(31):
        w.tick(t0 + 60 * i, v_ok=False, tu_ok=False, ss_ok=False, stations=[])
    for offset, core, linkage, label in (
        (0, False, False, "warming_up"),
        (899, False, False, "warming_up"),
        (900, True, False, "core_only"),
        (1799, True, False, "core_only"),
        (1800, True, True, "ready"),
    ):
        frame = w.frame(t0 + offset)
        assert (frame.core_ready, frame.linkage_ready, frame.gate_status["warmup"]) == (
            core,
            linkage,
            label,
        ), offset
        assert frame.gate_status["septa_feeds"] == frame.gate_status["indego_feed"] == "degraded"


def test_nogps_late_block_start_and_null_block_ghosts():
    w = _World()
    w.trip("OK1")
    w.trip("NOGPS1")
    w.trip("B1", block="BLK", start=hms(7))
    w.trip("B2", block="BLK", start=hms(7, 30))
    w.trip("B3", block=None)
    w.trip("B4", block="", start=hms(7, 30))
    w.trip("B5", block="", start=hms(7))
    for i in range(5):
        w.tick(w.t(8, i), gps=dict.fromkeys(("OK1", "B1", "B5"), MID), predicted=["NOGPS1"])
    frame = w.frame(w.t(8, 4))
    assert _ids(frame, "prediction_available_gps_missing") == {"NOGPS1"}
    assert _ids(frame, "late_block_start") == {"B2"}
    assert _ids(frame, "suspected_ghost") == {"B3", "B4"}  # NULL / empty block degrade cleanly


def test_stalled_excludes_vehicles_at_a_trip_terminal():
    w = _World()
    stops = [("S_A", hms(8)), ("S_B", hms(8, 10)), ("S_C", hms(8, 20))]
    for trip_id in ("STALL_MID", "STALL_TERM"):
        w.trip(trip_id, start=hms(8), end=hms(8, 20), stops=stops)
    for minute in range(12, 17):
        w.tick(
            w.t(8, minute),
            gps={"STALL_MID": STOPS["S_B"], "STALL_TERM": STOPS["S_A"]},
            predicted=["STALL_MID", "STALL_TERM"],
            stus=[w.stu(t, "S_B", w.t(8, 25)) for t in ("STALL_MID", "STALL_TERM")],
        )
    frame = w.frame(w.t(8, 16))
    assert _ids(frame, "stalled") == {"STALL_MID"}
    assert _ids(frame, "late") == {"STALL_TERM"}  # within 150 m of its first stop


@pytest.mark.parametrize("age", [300, 301, 420])
@pytest.mark.parametrize("kind", ["dock_starvation", "dock_overflow"])
def test_indego_station_freshness_with_healthy_neighbor(age: int, kind: EvidenceKind):
    w = _World()
    latest = w.t(8)
    as_of = latest + age
    for station, end in (("ST_A", latest), ("ST_B", as_of)):
        for i in range(5):
            t = end - 60 * (4 - i)
            bikes = 5 - i if kind == "dock_starvation" else 15 + i
            w.tick(t, septa=False, stations=[(station, t, bikes, 20 - bikes)])

    frame = w.frame(as_of)
    assert frame.feed_health["station_status"].status == "healthy"
    expected = {"ST_A", "ST_B"} if age == 300 else {"ST_B"}
    assert _ids(frame, kind, "station_id") == expected


@pytest.mark.parametrize("minute", [2, 4], ids=["history", "latest"])
@pytest.mark.parametrize(
    ("disabled", "starvation", "overflow"),
    [
        ("is_installed", False, False),
        ("is_renting", False, True),
        ("is_returning", True, False),
    ],
)
def test_indego_station_eligibility(minute: int, disabled: str, starvation: bool, overflow: bool):
    w = _World()
    start = w.t(8)
    for i in range(5):
        t = start + 60 * i
        w.tick(t, septa=False, stations=[("ST_A", t, 6 - i, 14 + i), ("ST_B", t, 14 + i, 6 - i)])
    w.con.execute(
        f"UPDATE station_status SET {disabled} = false WHERE last_reported = ?",
        [start + 60 * minute],
    )
    frame = w.frame(start + 240)
    assert _ids(frame, "dock_starvation", "station_id") == ({"ST_A"} if starvation else set())
    assert _ids(frame, "dock_overflow", "station_id") == ({"ST_B"} if overflow else set())

    # A new eligible report restores the fifth usable point in each series.
    t = start + 300
    w.tick(t, septa=False, stations=[("ST_A", t, 1, 19), ("ST_B", t, 19, 1)])
    frame = w.frame(t)
    assert _ids(frame, "dock_starvation", "station_id") == {"ST_A"}
    assert _ids(frame, "dock_overflow", "station_id") == {"ST_B"}


def test_indego_uninstalled_latest_blocks_older_forecast_and_linkage():
    w, ticks = _linkage_world()
    t = ticks[-1]
    assert _ids(w.frame(t), "coincident_pressure") == {"GHOST4"}
    w.con.execute("UPDATE station_status SET is_installed = false WHERE last_reported = ?", [t])
    # A later receipt of the same report cannot supersede the first receipt.
    w.tick(t + 60, septa=False, stations=[("ST_A", t, 3, 17)])
    for as_of in (t, t + 60):
        frame = w.frame(as_of)
        assert not _ids(frame, "dock_starvation", "station_id")
        assert not _ids(frame, "coincident_pressure")


def test_indego_rebalance_jump_resets_window():
    w = _World()
    t0 = w.t(8)
    # ST_A bikes: 15 x5, truck removes 9, then drains. ST_B docks mirror it (bikes added).
    a_bikes = [15] * 5 + [6, 5, 4, 3, 2]
    b_docks = [15] * 5 + [6, 5, 4, 3, 2]
    expected: dict[EvidenceKind, str] = {"dock_starvation": "ST_A", "dock_overflow": "ST_B"}
    loose = dataclasses.replace(DETECTION_CONFIG, indego_rebalance_jump=100)
    for i in range(10):
        t = t0 + 60 * i
        w.tick(
            t,
            septa=False,
            stations=[
                ("ST_A", t, a_bikes[i], 20 - a_bikes[i]),
                ("ST_B", t, 20 - b_docks[i], b_docks[i]),
            ],
        )
        frame = w.frame(t)
        assert frame.gate_status["indego_feed"] == "healthy"
        post_jump_reports = i - 4
        for kind, station in expected.items():
            fired = station in _ids(frame, kind, "station_id")
            assert fired == (post_jump_reports >= DETECTION_CONFIG.indego_min_reports), (kind, i)
        if 5 <= i < 9:  # without the reset the jump itself would read as starvation/overflow
            spurious = compute_frame(w.con, t, config=loose)
            assert _ids(spurious, "dock_starvation", "station_id") == {"ST_A"}
            assert _ids(spurious, "dock_overflow", "station_id") == {"ST_B"}


# --- 6. eval_forecast metrics -----------------------------------------------------------------


def _rates(*series: SeriesEvalResult) -> list[float]:
    metrics: list[AlertMetrics] = [m for s in series for m in (s.forecast_alerts, s.naive_alerts)]
    return [
        v for m in metrics for v in (m.precision, m.recall, m.false_alarm_rate) if v is not None
    ]


def test_eval_forecast_beats_persistence_on_a_ramp():
    con = open_connection(threads=1)
    t0 = _local(DAY, 8)
    con.execute("INSERT INTO station_information VALUES ('RAMP', 'Ramp', 39.95, -75.16, 30)")
    for k in range(41):
        t = t0 + 60 * k
        bikes = max(0, 28 - k)
        con.execute("INSERT INTO ticks VALUES (?, ?)", [f"t{t}", t])
        con.execute(
            "INSERT INTO station_status VALUES (?, ?, ?, 'RAMP', ?, ?, ?, 0, true, true, true, ?)",
            [f"t{t}", f"t{t}:station_status", t, bikes, 30 - bikes, bikes, t],
        )
    report = evaluate_connection(con)
    assert isinstance(report, ForecastEvalReport)
    assert (report.fixture_label, report.threshold, report.horizon_s) == ("in-memory", 2, 900)
    assert report.evaluated_ticks > 0
    for series in (report.bikes, report.docks):
        assert series.forecast_samples > 0
        assert series.forecast_mae is not None and series.persistence_mae is not None
        assert series.forecast_mae < series.persistence_mae
    assert all(0.0 <= r <= 1.0 for r in _rates(report.bikes, report.docks))


def test_eval_forecast_on_seeded_fixture(capsys: pytest.CaptureFixture[str]):
    report = evaluate_fixture_dir(FIXTURE)
    assert report.fixture_label == FIXTURE.name
    assert report.source == "seeded"
    assert report.evaluated_ticks > 0
    assert report.bikes.forecast_samples > 0 and report.docks.forecast_samples > 0
    assert report.bikes.forecast_mae is not None and report.bikes.persistence_mae is not None
    assert report.bikes.forecast_mae < report.bikes.persistence_mae
    assert all(0.0 <= r <= 1.0 for r in _rates(report.bikes, report.docks))

    assert main(["--fixture", str(FIXTURE), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == dataclasses.asdict(report)


# --- 7. Recorded regression on fixtures/rush-hour-phl -----------------------------------------

MANIFEST = RecordingManifest.model_validate_json((FIXTURE / "manifest.json").read_text())
SELECTABLE = [t.tick_closed_at for t in MANIFEST.ticks]


def _hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


@pytest.fixture(scope="module")
def recorded_con():
    con = open_connection(threads=1)
    load_tables_from_parquet(con, FIXTURE)
    yield con
    con.close()


@pytest.fixture
def recorded_frames(rush_hour_frames: Mapping[int, CorridorFrame]) -> Mapping[int, CorridorFrame]:
    return rush_hour_frames


def _minutes(frames: Mapping[int, CorridorFrame], kind: EvidenceKind, trip_id: str) -> set[str]:
    return {_hm(t) for t, f in frames.items() if trip_id in _ids(f, kind)}


def test_recorded_frames_are_deterministic(
    recorded_con: duckdb.DuckDBPyConnection, recorded_frames: Mapping[int, CorridorFrame]
):
    assert len(SELECTABLE) == 30 and (_hm(SELECTABLE[0]), _hm(SELECTABLE[-1])) == ("08:30", "08:59")
    for t in (SELECTABLE[0], SELECTABLE[12], SELECTABLE[-1]):
        a = compute_frame(recorded_con, t, recording_id=MANIFEST.recording_id).model_dump_json()
        b = compute_frame(recorded_con, t, recording_id=MANIFEST.recording_id).model_dump_json()
        assert a == b == recorded_frames[t].model_dump_json()


def test_recorded_frames_readiness_and_gates(recorded_frames: Mapping[int, CorridorFrame]):
    for t, frame in recorded_frames.items():
        assert frame.frame_id == f"{MANIFEST.recording_id}:{t}"
        assert frame.core_ready is True and frame.linkage_ready is True, _hm(t)
        assert frame.gate_status["static_match"] == "ok", _hm(t)
        for route_id in CURATED_ROUTE_IDS:
            assert frame.gate_status[f"route:{route_id}"] == "ok", (_hm(t), route_id)


def test_recorded_bus_scenarios(recorded_frames: Mapping[int, CorridorFrame]):
    frames = recorded_frames
    assert _minutes(frames, "suspected_ghost", "963519")
    ghost = _one(
        next(f for f in frames.values() if "963519" in _ids(f, "suspected_ghost")),
        "suspected_ghost",
        "963519",
    )
    assert ghost.corridor_id == "market-chestnut"

    assert _minutes(frames, "canceled", "868634")
    assert not _minutes(frames, "suspected_ghost", "868634")

    assert _minutes(frames, "stalled", "869320") == {f"08:{m}" for m in range(42, 47)}
    assert _minutes(frames, "late", "869320") == {f"08:{m}" for m in range(47, 60)}

    bunches = {e.evidence_id for f in frames.values() for e in f.evidence if e.kind == "bunching"}
    assert "EV-BUNCH-girard-967142-967203" in bunches


def test_recorded_dock_scenarios(recorded_frames: Mapping[int, CorridorFrame]):
    starved = set().union(
        *(_ids(f, "dock_starvation", "station_id") for f in recorded_frames.values())
    )
    overflow = set().union(
        *(_ids(f, "dock_overflow", "station_id") for f in recorded_frames.values())
    )
    assert {"bcycle_indego_3462", "bcycle_indego_3039"} <= starved
    assert "bcycle_indego_3049" in overflow

    links = [
        e
        for f in recorded_frames.values()
        for e in f.evidence
        if e.kind == "coincident_pressure"
        and (e.trip_id, e.station_id) == ("963519", "bcycle_indego_3462")
    ]
    assert links
    for e in links:
        assert e.relationship == "associated_with"
        assert "Bike availability fell during the same service gap" in e.summary


def test_recorded_evidence_language_and_unique_ids(recorded_frames: Mapping[int, CorridorFrame]):
    banned = ("caused_by", "caused by", "because of")
    for t, frame in recorded_frames.items():
        ids = [e.evidence_id for e in frame.evidence]
        assert len(ids) == len(set(ids)), _hm(t)
        for e in frame.evidence:
            text = f"{e.summary} {e.relationship or ''}".lower()
            assert not any(b in text for b in banned), (_hm(t), e.evidence_id)


class _StopProbe(_Detector):
    def __init__(self, w: _World, t: int) -> None:
        super().__init__(w.con, t, "test", DETECTION_CONFIG)
        self.lookups: list[str] = []

    def q(self, sql, params=()):
        if "FROM curated_stop_times " in sql and "stop_sequence" in sql:
            self.lookups.append("lazy" if "WHERE corridor_id = ?" in sql else "batch")
        return super().q(sql, params)


def test_bunching_batches_only_needed_keys_and_preserves_fallbacks():
    w = _World()
    t = w.t(8)
    stops = [("S_A", hms(7)), ("S_B", hms(8, 10)), ("S_A", hms(8, 20))]
    for tid in ("A", "B", "C"):
        w.trip(tid, stops=stops)
    w._insert(
        "curated_stop_times",
        [
            ("other", "A", "R1", 0, "S_B", 1, hms(8), hms(8)),
            ("other", "B", "R1", 0, "S_C", 1, hms(9), hms(9)),
        ],
    )
    w.tick(
        t,
        gps={"A": MID},
        predicted=["A", "B"],
        canceled=["C"],
        stus=[w.stu(tid, "S_B", t + 120) for tid in ("A", "A", "B", "C")],
    )
    detector = _StopProbe(w, t)
    detector.run()
    assert detector.lookups == ["batch"]
    assert set(detector._curated_stops) == {("syn", "A"), ("syn", "B"), ("other", "A")}
    trip = detector.schedule.trips[("A", w.ymd)]
    expected = [(i, sid, sec, sec) for i, (sid, sec) in enumerate(stops, 1)]
    for _ in range(2):
        detector.load_rt()
        detector.walk()
        assert detector.curated_stops("syn", trip) == expected
        assert detector.curated_stops("absent", trip) == []
    assert detector.lookups == ["batch", "lazy"]


@pytest.mark.parametrize("case", ["missing", "rejected", "singleton", "stale"])
def test_bunching_skips_unusable_updates_and_keeps_singletons_lazy(case):
    w = _World()
    t = w.t(8)
    for tid in ("A", "B", "C"):
        w.trip(tid, stops=[("S_B", hms(8, 10))])
    stus = [
        w.stu("C", "S_B", t),
        w.stu("B", "S_B", t, "bad"),
        {**w.stu("A", "S_B", t), "schedule_relationship": "SKIPPED"},
    ]
    if case != "rejected":
        stus.extend([w.stu("A", "S_B", t)] * 2)
    if case in ("missing", "stale"):
        stus.append(w.stu("B", "S_B", t))
    w.tick(t, gps={"A": MID}, predicted=["A", "B"], canceled=["C"], stus=stus)
    if case == "missing":
        w.con.execute("DELETE FROM polls WHERE feed = 'vehicles'")
    if case == "stale":
        t += 600
        w.tick(t, gps={"A": MID}, predicted=["A"], v_header=t - 600, stus=[w.stu("C", "S_B", t)])
    detector = _StopProbe(w, t)
    detector.run()
    assert detector.lookups == {"singleton": ["lazy"], "stale": ["batch"]}.get(case, [])


def test_bunching_ambiguous_service_does_not_trigger_batch():
    w = _World()
    t = w.t(4)
    w.trip("AMB", start=hms(5), end=hms(27), stops=[("S_B", hms(6))])
    w.trip("OK", start=hms(3), end=hms(6), stops=[("S_B", hms(5))])
    w.tick(
        t,
        gps={"OK": MID},
        predicted=["OK"],
        stus=[{**w.stu("AMB", "S_B", t), "start_date": None}, w.stu("OK", "S_B", t)],
    )
    detector = _StopProbe(w, t)
    detector.run()
    assert detector.lookups == ["lazy"]
    assert set(detector._curated_stops) == {("syn", "OK")}


def test_bunching_short_headway_on_time_not_flagged_and_normal_headway_flagged():
    w = _World()
    # Two trips scheduled 60s apart (< 120s floor) running on time must NOT bunch;
    # two trips scheduled 600s apart bunched to 140s (< max(120, 0.25 * 600) = 150s) MUST bunch.
    w.trip(
        "S1",
        start=hms(7),
        end=hms(10),
        stops=[("S_A", hms(7)), ("S_B", hms(8, 10)), ("S_C", hms(10))],
    )
    w.trip(
        "S2",
        start=hms(7, 1),
        end=hms(10, 1),
        stops=[("S_A", hms(7, 1)), ("S_B", hms(8, 11)), ("S_C", hms(10, 1))],
    )
    w.trip(
        "N1",
        start=hms(7, 20),
        end=hms(10, 20),
        stops=[("S_A", hms(7, 20)), ("S_B", hms(8, 30)), ("S_C", hms(10, 20))],
    )
    w.trip(
        "N2",
        start=hms(7, 30),
        end=hms(10, 30),
        stops=[("S_A", hms(7, 30)), ("S_B", hms(8, 40)), ("S_C", hms(10, 30))],
    )
    t = w.t(8)
    w.tick(
        t,
        gps={"S1": MID, "S2": MID, "N1": MID, "N2": MID},
        predicted=["S1", "S2", "N1", "N2"],
        stus=[
            w.stu("S1", "S_B", w.t(8, 10)),
            w.stu("S2", "S_B", w.t(8, 11)),  # 60s gap == 60s headway (on time)
            w.stu("N1", "S_B", w.t(8, 37, 40)),
            w.stu("N2", "S_B", w.t(8, 40)),  # 140s gap < 150s (0.25 * 600s)
        ],
    )
    bunches = {e.evidence_id for e in w.frame(t).evidence if e.kind == "bunching"}
    assert "EV-BUNCH-syn-S1-S2" not in bunches
    assert "EV-BUNCH-syn-N1-N2" in bunches


def test_late_block_start_does_not_accumulate_ghost_streak_or_linkage():
    w = _World()
    w.trip("OK1", stops=[("S_A", hms(7)), ("S_B", hms(8, 15)), ("S_C", hms(10))])
    w.trip("PREV", start=hms(7), end=hms(8, 30), block="BLK1")
    w.trip(
        "NEXT",
        start=hms(7, 50),
        end=hms(9, 30),
        block="BLK1",
        stops=[("S_A", hms(7, 50)), ("S_B", hms(8, 15)), ("S_C", hms(9, 30))],
    )
    t0 = w.t(8)
    # Four polls where PREV is still running: NEXT is late_block_start, never builds ghost streak.
    for i in range(4):
        w.tick(t0 + 60 * i, gps={"OK1": MID, "PREV": MID}, predicted=["OK1", "PREV"])
    # On the first poll after PREV finishes, NEXT should NOT immediately fire suspected_ghost.
    w.tick(t0 + 240, gps={"OK1": MID}, predicted=["OK1"])
    assert "NEXT" not in _ids(w.frame(t0 + 240), "suspected_ghost")


def test_polling_silence_followed_by_failed_poll_resets_streak():
    w = _ghost_world()
    t0 = w.t(8)
    for i in range(3):
        _septa_tick(w, t0 + 60 * i)  # last healthy header = t0 + 115, stale at t0 + 295
    # Polling silence until a failed poll at t0 + 500, then recovery at t0 + 650 (> 300s past t0 + 295).
    _septa_tick(w, t0 + 500, v_ok=False, tu_ok=False)
    _septa_tick(w, t0 + 650)
    assert "GHOST" not in _ids(w.frame(t0 + 650), "suspected_ghost")


def test_preroll_boundary_includes_earliest_tick_when_vehicles_finishes_before_tick_closed_at():
    w = _World()
    w.trip("OK1")
    w.trip(
        "GHOST",
        start=hms(7),
        end=hms(10),
        stops=[("S_A", hms(7)), ("S_B", hms(8, 30)), ("S_C", hms(10))],
    )
    t_first = w.t(8, 30)
    # Earliest pre-roll tick has tick_closed_at = t_first - 1800, but vehicles finished 5s earlier.
    for off in range(-1800, 1, 60):
        t = t_first + off
        missing = -1800 <= off <= -1620
        gps = {"OK1": MID} if missing else {"OK1": MID, "GHOST": MID}
        pred = ["OK1"] if missing else ["OK1", "GHOST"]
        bikes = 15 if off < -660 else max(1, 15 - (off + 660) // 60 - 1)
        w.tick(
            t,
            gps=gps,
            predicted=pred,
            stations=[("ST_A", t, bikes, 20 - bikes)],
            v_lead=5 if off == -1800 else 0,
        )
    assert _ids(w.frame(t_first), "coincident_pressure") == {"GHOST"}
