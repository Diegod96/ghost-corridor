"""Record a replay fixture bundle: 14 Parquet tables, raw feed samples, and manifest.json.

Hits the network (live SEPTA + Indego); not run by pytest.

  --mode live            poll the real feeds every --interval seconds. Default output is tmp/.
  --mode seed-rush-hour  replay a weekday 08:00-08:59 ET rush hour synthesized from the real
                         SEPTA schedule and live Indego baseline, with four scripted incidents.

Usage: uv run --directory backend python scripts/record_fixture.py --mode seed-rush-hour
"""

import argparse
import asyncio
import bisect
import ctypes
import io
import itertools
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from google.transit import gtfs_realtime_pb2 as rt

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.config import DETECTION_CONFIG, Settings, load_settings
from app.corridors import CURATED_ROUTE_IDS
from app.db import SCHEMA_TABLES, DatabaseWorker, export_tables_to_parquet
from app.feeds import (
    FeedFetchOutcome,
    decode_indego_station_info,
    trim_gtfs_rt_pb,
)
from app.gtfs_etl import extract_google_bus_zip, haversine_m, load_static_gtfs
from app.schemas import FeedName, ManifestTick, PollRecord, RecordingManifest
from app.tick import FEED_ORDER, SERVICE_ALERTS_FEED, run_tick

TZ = ZoneInfo(DETECTION_CONFIG.timezone)
SEED_RECORDING_ID = "rush-hour-phl"
SEED_OUT = Path("fixtures") / SEED_RECORDING_ID
SEED_START = (8, 0)  # 08:00 ET
GHOST_GAP_MIN = 32  # ghost trip disappears at 08:32
STALL_MIN, STALL_TICKS = 33, 13  # broad bus frozen 08:33..08:46, ends 15 min late
BUNCH_RAMP = (25, 40)  # girard leader falls behind 08:25..08:40
CANCEL_NOTICE_MIN = 10  # canceled trip announced at 08:10


# --- fetching ---------------------------------------------------------------------------------


async def _get(client: httpx.AsyncClient, url: str) -> bytes:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.content


def _compact_json(raw: bytes) -> bytes:
    return json.dumps(json.loads(raw), separators=(",", ":")).encode()


def _feed_version(gtfs: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(gtfs)) as outer:
        inner = zipfile.ZipFile(io.BytesIO(outer.read("google_bus.zip")))
    with inner:
        if "feed_info.txt" not in inner.namelist():
            return "unknown"
        header, row = inner.read("feed_info.txt").decode("utf-8-sig").splitlines()[:2]
    return dict(zip(header.split(","), row.split(","), strict=False)).get("feed_version", "unknown")


# --- seed-rush-hour: schedule access ----------------------------------------------------------


@dataclass
class Trip:
    trip_id: str
    route_id: str
    direction_id: int | None
    block_id: str | None
    start_sec: int
    end_sec: int
    # (stop_sequence, stop_id, arr_sec, dep_sec, lat, lon), ordered by stop_sequence
    stops: list[tuple[int, str, int, int, float, float]]
    curated: dict[str, list[tuple[str, int, int]]]  # corridor_id -> [(stop_id, seq, arr_sec)]


def _active_service_ids(con: Any, service_date: str) -> list[str]:
    weekday = datetime.strptime(service_date, "%Y%m%d").strftime("%A").lower()
    rows = con.execute(
        f"SELECT service_id FROM calendar WHERE {weekday} = 1 AND start_date <= $1 "
        "AND end_date >= $1 "
        "UNION SELECT service_id FROM calendar_dates WHERE date = $1 AND exception_type = 1 "
        "EXCEPT SELECT service_id FROM calendar_dates WHERE date = $1 AND exception_type = 2 "
        "ORDER BY 1",
        [service_date],
    ).fetchall()
    return [r[0] for r in rows]


def _load_trips(con: Any, gtfs_dir: Path, service_ids: list[str], lo: int, hi: int) -> list[Trip]:
    """Real trips running in [lo, hi] seconds-of-service-day, with their stop paths."""
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _seed_trips AS SELECT * FROM trip_spans "
        "WHERE service_id IN (SELECT unnest($1::VARCHAR[])) AND start_sec <= $3 AND end_sec >= $2",
        [service_ids, lo, hi],
    )
    path_rows = con.execute(
        "SELECT st.trip_id, CAST(st.stop_sequence AS INTEGER) AS seq, st.stop_id, "
        "CAST(split_part(st.arrival_time, ':', 1) AS INTEGER) * 3600 "
        "+ CAST(split_part(st.arrival_time, ':', 2) AS INTEGER) * 60 "
        "+ CAST(split_part(st.arrival_time, ':', 3) AS INTEGER), "
        "CAST(split_part(st.departure_time, ':', 1) AS INTEGER) * 3600 "
        "+ CAST(split_part(st.departure_time, ':', 2) AS INTEGER) * 60 "
        "+ CAST(split_part(st.departure_time, ':', 3) AS INTEGER), "
        "s.stop_lat, s.stop_lon "
        "FROM read_csv(?, header = true, all_varchar = true) st "
        "JOIN stops s USING (stop_id) "
        "WHERE st.trip_id IN (SELECT trip_id FROM _seed_trips) "
        "AND trim(st.arrival_time) <> '' AND trim(st.departure_time) <> '' "
        "ORDER BY st.trip_id, seq",
        [str(gtfs_dir / "stop_times.txt")],
    ).fetchall()
    curated_rows = con.execute(
        "SELECT corridor_id, trip_id, stop_id, stop_sequence, arrival_sec FROM curated_stop_times "
        "WHERE trip_id IN (SELECT trip_id FROM _seed_trips) "
        "ORDER BY corridor_id, trip_id, stop_sequence"
    ).fetchall()
    span_rows = con.execute(
        "SELECT trip_id, route_id, direction_id, block_id, start_sec, end_sec FROM _seed_trips "
        "ORDER BY trip_id"
    ).fetchall()
    con.execute("DROP TABLE _seed_trips")

    paths: dict[str, list[tuple[int, str, int, int, float, float]]] = defaultdict(list)
    for trip_id, seq, stop_id, arr, dep, lat, lon in path_rows:
        paths[trip_id].append((seq, stop_id, arr, dep, lat, lon))
    curated: dict[str, dict[str, list[tuple[str, int, int]]]] = defaultdict(dict)
    for corridor_id, trip_id, stop_id, seq, arr in curated_rows:
        curated[trip_id].setdefault(corridor_id, []).append((stop_id, seq, arr))
    return [
        Trip(*span, stops=paths[span[0]], curated=curated.get(span[0], {}))
        for span in span_rows
        if len(paths[span[0]]) >= 2
    ]


# --- seed-rush-hour: movement -----------------------------------------------------------------


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return round((math.degrees(math.atan2(y, x)) + 360) % 360, 2)


def _locate(trip: Trip, e: int) -> tuple[float, float, float, float, int, bool]:
    """(lat, lon, bearing, speed_mps, next_stop_index, stopped) at schedule-second e."""
    stops = trip.stops
    i = max(0, min(bisect.bisect_right([s[2] for s in stops], e) - 1, len(stops) - 2))
    _, _, _, dep, lat1, lon1 = stops[i]
    _, _, arr2, _, lat2, lon2 = stops[i + 1]
    bearing = _bearing(lat1, lon1, lat2, lon2)
    if e <= dep:
        return lat1, lon1, bearing, 0.0, i, True
    frac = min(1.0, (e - dep) / max(1, arr2 - dep))
    speed = haversine_m(lat1, lon1, lat2, lon2) / max(1, arr2 - dep)
    lat, lon = lat1 + (lat2 - lat1) * frac, lon1 + (lon2 - lon1) * frac
    return lat, lon, bearing, round(speed, 2), i + 1, False


def _ramp(x: int, x0: int, x1: int, y0: float, y1: float) -> float:
    if x <= x0:
        return y0
    if x >= x1:
        return y1
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


# --- seed-rush-hour: scenario selection -------------------------------------------------------


@dataclass
class Scenario:
    ghost: Trip
    ghost_station: str
    stalled: Trip
    stall_station: str
    bunch_leader: Trip
    bunch_follower: Trip
    bunch_delay: int
    canceled: Trip
    fill_station: str


def _pick_scenario(
    trips: list[Trip], sod0: int, adjacency: list[tuple[str, str, str, float]], totals: dict
) -> Scenario:

    def m(minute: int) -> int:  # seconds-of-service-day at 08:00 + minute
        return sod0 + 60 * minute

    by_corridor: dict[str, list[Trip]] = defaultdict(list)
    for t in trips:
        for corridor_id in t.curated:
            by_corridor[corridor_id].append(t)
    near: dict[tuple[str, str], list[str]] = defaultdict(list)
    for corridor_id, stop_id, station_id, _ in sorted(adjacency, key=lambda a: a[3]):
        near[(corridor_id, stop_id)].append(station_id)
    used_stations: set[str] = set()

    def station_for(corridor_id: str, stops: list[tuple[str, int, int]], min_total: int) -> str:
        for stop_id, _, _ in stops:
            for sid in near[(corridor_id, stop_id)]:
                if sid not in used_stations and totals.get(sid, 0) >= min_total:
                    used_stations.add(sid)
                    return sid
        raise SystemExit(f"no adjacent Indego station with >= {min_total} docks on {corridor_id}")

    def first(candidates: list[Trip], what: str) -> Trip:
        if not candidates:
            raise SystemExit(f"no real SEPTA trip fits the {what} scenario")
        return min(candidates, key=lambda t: (t.start_sec, t.trip_id))

    def upcoming(t: Trip, corridor_id: str, lo: int, hi: int) -> list[tuple[str, int, int]]:
        return [s for s in t.curated.get(corridor_id, []) if lo <= s[2] <= hi]

    # Ghost: a market-chestnut trip running 08:15..08:55 that vanishes at 08:32.
    gap = m(GHOST_GAP_MIN)
    ghost = first(
        [
            t
            for t in by_corridor["market-chestnut"]
            if t.start_sec <= m(15)
            and t.end_sec >= m(55)
            and upcoming(t, "market-chestnut", gap, m(50))
        ],
        "ghost",
    )
    ghost_station = station_for(
        "market-chestnut", upcoming(ghost, "market-chestnut", gap, m(50)), 15
    )

    # Stalled + late: a broad trip mid-route 08:25..08:55 with curated stops after the stall.
    stall = m(STALL_MIN)
    stalled = first(
        [
            t
            for t in by_corridor["broad"]
            if t.start_sec <= m(25)
            and t.end_sec >= m(55)
            and len(upcoming(t, "broad", stall + 60, m(55))) >= 3
        ],
        "stalled",
    )
    stall_station = station_for("broad", upcoming(stalled, "broad", stall + 60, m(55)), 12)

    # Bunching: two consecutive same-direction G1 trips whose headway at shared curated stops is
    # steady, so delaying the leader by (headway - 45 s) puts them < 90 s apart; the pair reaches
    # the curated stretch only after the leader's delay has fully built up (08:40).
    girard = sorted(by_corridor["girard"], key=lambda t: (t.direction_id or 0, t.start_sec))
    pairs = []
    for lead, follow in itertools.pairwise(girard):
        if lead.direction_id != follow.direction_id or lead.start_sec > m(25):
            continue
        lead_arr = {s: a for s, _, a in lead.curated["girard"]}
        shared = [(a, a - lead_arr[s]) for s, _, a in follow.curated["girard"] if s in lead_arr]
        gaps = [gap for _, gap in shared]
        if len(gaps) >= 6 and min(a for a, _ in shared) >= m(42) and 240 <= min(gaps) <= 600:
            pairs.append((max(gaps) - min(gaps), lead.trip_id, lead, follow, min(gaps) - 45))
    if not pairs or min(pairs, key=lambda p: p[:2])[0] > 40:
        raise SystemExit("no real G1 trip pair fits the bunching scenario")
    _, _, leader, follower, bunch_delay = min(pairs, key=lambda p: p[:2])

    # Canceled: a spruce-pine trip due to start inside the selectable window.
    canceled = first(
        [t for t in by_corridor["spruce-pine"] if m(35) <= t.start_sec <= m(50)], "canceled"
    )
    fill_station = station_for("spruce-pine", canceled.curated["spruce-pine"], 16)

    return Scenario(
        ghost,
        ghost_station,
        stalled,
        stall_station,
        leader,
        follower,
        bunch_delay,
        canceled,
        fill_station,
    )


# --- seed-rush-hour: feed synthesis -----------------------------------------------------------


def _hms(sec: int) -> str:
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


class RushHourSeed:
    def __init__(
        self,
        trips: list[Trip],
        scenario: Scenario,
        service_date: str,
        midnight: int,
        sod0: int,
        station_status: dict[str, Any],
        station_ids: set[str],
    ) -> None:
        self.trips, self.sc, self.service_date = trips, scenario, service_date
        self.midnight, self.sod0 = midnight, sod0
        blocks = sorted({t.block_id or t.trip_id for t in trips})
        self.vehicle_of = {b: str(3001 + i) for i, b in enumerate(blocks)}
        self.base_delay = {t.trip_id: random.Random(t.trip_id).randint(0, 120) for t in trips}
        for t in (scenario.ghost, scenario.stalled, scenario.bunch_leader, scenario.bunch_follower):
            self.base_delay[t.trip_id] = 0
        self.baseline = [
            s for s in station_status["data"]["stations"] if s["station_id"] in station_ids
        ]

    def _minute(self, sod: int) -> int:
        return (sod - self.sod0) // 60

    def _delay(self, trip: Trip, sod: int) -> int:
        sc, minute = self.sc, self._minute(sod)
        if trip is sc.stalled:
            return 120 + 60 * max(0, min(minute - STALL_MIN, STALL_TICKS))
        if trip is sc.bunch_leader:
            return round(_ramp(minute, *BUNCH_RAMP, 0, sc.bunch_delay))
        return self.base_delay[trip.trip_id]

    def gtfs_rt(self, tick_ts: int) -> tuple[bytes, bytes]:
        sc, sod = self.sc, tick_ts - self.midnight
        vp, tu = rt.FeedMessage(), rt.FeedMessage()
        for feed in (vp, tu):
            feed.header.gtfs_realtime_version = "2.0"
            feed.header.incrementality = rt.FeedHeader.FULL_DATASET
            feed.header.timestamp = tick_ts - 5
        for trip in self.trips:
            if trip is sc.canceled:
                if self._minute(sod) >= CANCEL_NOTICE_MIN and sod <= trip.end_sec:
                    ent = tu.entity.add(id=f"{trip.trip_id}_canceled")
                    self._descriptor(ent.trip_update.trip, trip)
                    ent.trip_update.trip.schedule_relationship = rt.TripDescriptor.CANCELED
                    ent.trip_update.timestamp = tick_ts - 8
                continue
            if trip is sc.ghost and self._minute(sod) >= GHOST_GAP_MIN:
                continue
            delay = self._delay(trip, sod)
            e = sod - delay
            if not trip.start_sec <= e <= trip.end_sec:
                continue
            lat, lon, bearing, speed, nxt, stopped = _locate(trip, e)
            if trip is sc.stalled and STALL_MIN <= self._minute(sod) <= STALL_MIN + STALL_TICKS:
                # delay grows 60 s/min, so e (and the position) is frozen; add +-2 m GPS wobble
                lat += (self._minute(sod) % 3 - 1) * 0.00002
                speed, stopped = 0.0, False
            vehicle_id = self.vehicle_of[trip.block_id or trip.trip_id]
            next_stop = trip.stops[nxt]

            ent = vp.entity.add(id=vehicle_id)
            v = ent.vehicle
            self._descriptor(v.trip, trip)
            v.position.latitude, v.position.longitude = lat, lon
            v.position.bearing, v.position.speed = bearing, speed
            v.current_stop_sequence, v.stop_id = next_stop[0], next_stop[1]
            v.current_status = (
                rt.VehiclePosition.STOPPED_AT if stopped else rt.VehiclePosition.IN_TRANSIT_TO
            )
            v.timestamp = tick_ts - 8
            v.vehicle.id = v.vehicle.label = vehicle_id

            ent = tu.entity.add(id=f"{trip.trip_id}_{vehicle_id}")
            u = ent.trip_update
            self._descriptor(u.trip, trip)
            u.vehicle.id = vehicle_id
            u.timestamp = tick_ts - 8
            curated = {s for stops in trip.curated.values() for s, _, _ in stops}
            for i, (seq, stop_id, arr, _, _, _) in enumerate(trip.stops[nxt:], start=nxt):
                if i == nxt or stop_id in curated:
                    stu = u.stop_time_update.add(stop_sequence=seq, stop_id=stop_id)
                    stu.arrival.time = self.midnight + arr + delay
        return vp.SerializeToString(), tu.SerializeToString()

    def _descriptor(self, d: Any, trip: Trip) -> None:
        d.trip_id, d.route_id = trip.trip_id, trip.route_id
        d.start_time, d.start_date = _hms(trip.start_sec), self.service_date
        d.schedule_relationship = rt.TripDescriptor.SCHEDULED
        if trip.direction_id is not None:
            d.direction_id = trip.direction_id

    def station_status(self, tick_ts: int) -> bytes:
        sc, minute = self.sc, self._minute(tick_ts - self.midnight)
        bikes_at: dict[str, Callable[[int], float]] = {
            # ghost-adjacent dock drains 14 -> 1 between 5 and 18 min after the bus vanishes
            sc.ghost_station: lambda mi: _ramp(mi, GHOST_GAP_MIN + 5, GHOST_GAP_MIN + 18, 14, 1),
            sc.stall_station: lambda mi: _ramp(mi, 20, 50, 11, 2),
            sc.fill_station: lambda mi: _ramp(mi, 25, 55, 3, 15),
        }
        stations = []
        for base in self.baseline:
            s: dict[str, Any] = {**base, "last_reported": tick_ts - 15}
            if s["station_id"] in bikes_at:
                total = base["num_bikes_available"] + base["num_docks_available"]
                bikes = round(bikes_at[s["station_id"]](minute))
                electric = min(bikes, base.get("num_bikes_available_types", {}).get("electric", 0))
                s["num_bikes_available"], s["num_docks_available"] = bikes, total - bikes
                s["num_bikes_available_types"] = {
                    "classic": bikes - electric,
                    "smart": 0,
                    "electric": electric,
                }
            stations.append(s)
        payload = {
            "last_updated": tick_ts,
            "ttl": 0,
            "version": "2.1",
            "data": {"stations": stations},
        }
        return json.dumps(payload, separators=(",", ":")).encode()


def _fetchers(tick_ts: int, payloads: dict[FeedName, bytes]) -> dict[FeedName, Any]:
    def make(feed: FeedName) -> Callable[[], Any]:
        async def fetch() -> FeedFetchOutcome:
            return FeedFetchOutcome(feed, tick_ts - 1, tick_ts, 200, True, None, payloads[feed])

        return fetch

    return {feed: make(feed) for feed in payloads}


async def _record_seed(
    db: DatabaseWorker,
    args: argparse.Namespace,
    gtfs: bytes,
    status: dict[str, Any],
    recording_id: str,
) -> tuple[list[int], str]:
    y, mo, d = int(args.service_date[:4]), int(args.service_date[4:6]), int(args.service_date[6:])
    midnight = int((datetime(y, mo, d, 12, tzinfo=TZ) - timedelta(hours=12)).timestamp())
    start = int(datetime(y, mo, d, *SEED_START, tzinfo=TZ).timestamp())
    tick_ts = [start + 60 * i for i in range(args.ticks)]
    sod0 = start - midnight

    with tempfile.TemporaryDirectory() as tmp:
        gtfs_dir = extract_google_bus_zip(gtfs, Path(tmp))

        def load(con: Any) -> tuple[list[Trip], list[Any], set[str]]:
            services = _active_service_ids(con, args.service_date)
            trips = _load_trips(con, gtfs_dir, services, sod0, tick_ts[-1] - midnight)
            adjacency = con.execute(
                "SELECT corridor_id, stop_id, station_id, distance_m FROM stop_station_adjacency "
                "ORDER BY corridor_id, stop_id, station_id"
            ).fetchall()
            ids = con.execute("SELECT station_id FROM station_information").fetchall()
            return trips, adjacency, {r[0] for r in ids}

        trips, adjacency, station_ids = await db.run(load)

    totals = {
        s["station_id"]: s["num_bikes_available"] + s["num_docks_available"]
        for s in status["data"]["stations"]
        if s["station_id"] in station_ids
    }
    sc = _pick_scenario(trips, sod0, adjacency, totals)
    seed = RushHourSeed(trips, sc, args.service_date, midnight, sod0, status, station_ids)
    for ts in tick_ts:
        vp, tu = seed.gtfs_rt(ts)
        payloads: dict[FeedName, bytes] = {
            "vehicles": vp,
            "trip_updates": tu,
            "station_status": seed.station_status(ts),
        }
        await run_tick(
            db,
            fetchers=_fetchers(ts, payloads),
            clock=lambda ts=ts: ts,
            tick_id=f"{recording_id}_{ts:010d}",
        )
    notes = (
        f"seed-rush-hour: {len(trips)} real SEPTA trips active {args.service_date} 08:00-08:59 ET "
        f"from the real schedule; live Indego baseline. Scenarios: suspected ghost trip "
        f"{sc.ghost.trip_id} (route {sc.ghost.route_id}, market-chestnut) missing from "
        f"08:{GHOST_GAP_MIN} with dock {sc.ghost_station} draining 14->1; stalled/late trip "
        f"{sc.stalled.trip_id} (route {sc.stalled.route_id}, broad) frozen 08:{STALL_MIN}-"
        f"08:{STALL_MIN + STALL_TICKS}, +15 min, dock {sc.stall_station} draining; bunched "
        f"G1 trips {sc.bunch_leader.trip_id}/{sc.bunch_follower.trip_id} (girard); canceled trip "
        f"{sc.canceled.trip_id} (route {sc.canceled.route_id}, spruce-pine); dock "
        f"{sc.fill_station} filling."
    )
    return tick_ts, notes


async def _record_live(
    db: DatabaseWorker, args: argparse.Namespace, settings: Settings, client: httpx.AsyncClient
) -> tuple[list[int], list[PollRecord]]:
    tick_ts = []
    polls = []
    for i in range(args.ticks):
        began = time.monotonic()
        result = await run_tick(db, settings=settings, client=client)
        tick_ts.append(result.tick_closed_at)
        polls.extend(result.polls)
        statuses = ", ".join(
            f"{p.feed}={p.entity_count} rows" if p.ok else f"{p.feed}={p.error_code}"
            for p in result.polls
        )
        print(f"tick {i + 1}/{args.ticks} {result.tick_id}: {statuses}", flush=True)
        if i + 1 < args.ticks:
            await asyncio.sleep(max(0.0, args.interval - (time.monotonic() - began)))
    return tick_ts, polls


def _selectable_ticks(tick_ts: list[int], pre_roll_minutes: int) -> list[int]:
    if any(a >= b for a, b in itertools.pairwise(tick_ts)):
        raise SystemExit("capture tick timestamps must increase")
    edge = tick_ts[0] + 60 * pre_roll_minutes
    selectable = [ts for ts in tick_ts if ts >= edge]
    if not selectable:
        raise SystemExit(f"capture ended before the {pre_roll_minutes}-minute warmup elapsed")
    return selectable


def _live_quality(polls: Sequence[PollRecord]) -> str:
    """Check source timestamps and keep successful-but-stale polls visible in the provenance."""
    checks = []
    for feed in FEED_ORDER:
        limit = (
            DETECTION_CONFIG.indego_freshness_s
            if feed == "station_status"
            else DETECTION_CONFIG.septa_freshness_s
        )
        samples = [p for p in polls if p.feed == feed]
        source_times: set[int] = set()
        observed = 0
        ages = []
        for poll in samples:
            if not poll.ok or not poll.entity_count or poll.header_ts is None:
                continue
            age = poll.completed_at - poll.header_ts
            ages.append(age)
            if not -5 <= age <= limit:  # allow a small publisher clock skew
                continue
            # A changing GBFS envelope alone cannot establish that docks reported new values.
            source_ts = poll.max_entity_ts if feed == "station_status" else poll.header_ts
            if source_ts is None or not -5 <= poll.completed_at - source_ts <= limit:
                continue
            observed += 1
            source_times.add(source_ts)
        if len(source_times) < 2:
            raise SystemExit(
                f"{feed}: need at least two distinct fresh observations; "
                f"{observed}/{len(samples)} polls passed the timestamp and row checks"
            )
        passed = sum(p.ok for p in samples)
        checks.append(
            f"{feed} decoded {passed}/{len(samples)} polls, {observed} fresh and nonempty, "
            f"{len(source_times)} distinct source timestamps, header age {min(ages)}–{max(ages)}s"
        )
    if alerts := _alert_quality(polls):
        checks.append(alerts)
    return ". ".join(checks)


def _alert_quality(polls: Sequence[PollRecord]) -> str | None:
    """Describe the optional alert feed. Empty, stale or failed polls never reject a capture."""
    samples = [p for p in polls if p.feed == SERVICE_ALERTS_FEED]
    if not samples:
        return None
    decoded = [p for p in samples if p.ok]
    ages = [p.completed_at - p.header_ts for p in decoded if p.header_ts is not None]
    fresh = sum(-5 <= age <= DETECTION_CONFIG.septa_freshness_s for age in ages)
    counts = [p.entity_count for p in decoded]
    errors = Counter(p.error_code or "unknown" for p in samples if not p.ok)
    parts = [f"{SERVICE_ALERTS_FEED} (optional) decoded {len(decoded)}/{len(samples)} polls"]
    if decoded:
        parts.append(f"{fresh} fresh")
        parts.append(f"{min(counts)}–{max(counts)} curated-corridor alerts per poll")
    if ages:
        parts.append(f"header age {min(ages)}–{max(ages)}s")
    if errors:
        parts.append("failed: " + ", ".join(f"{n} {code}" for code, n in sorted(errors.items())))
    return ", ".join(parts)


def _local_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).isoformat()


def _live_manifest_text(
    tick_ts: list[int], polls: Sequence[PollRecord], interval: float, settings: Settings
) -> tuple[str, str]:
    local = datetime.fromtimestamp(tick_ts[0], TZ)
    label = f"Philadelphia {local:%Y-%m-%d %H:%M %Z} (Observed)"
    notes = (
        f"Live capture of {len(tick_ts)} ticks at ~{interval:g}-second intervals "
        f"from {_local_time(tick_ts[0])} "
        f"through {_local_time(tick_ts[-1])} (warmup included). "
        "Observed SEPTA GTFS-RT and Indego GBFS, with no scripted incidents. "
        f"SEPTA vehicle positions came from {settings.septa_vehicles_url} "
        f"and trip updates came from {settings.septa_trip_updates_url}. "
        "Supplemental samples were fetched during preflight, before the first committed tick. "
        f"{_live_quality(polls)}."
    )
    return label, notes


# --- main -------------------------------------------------------------------------------------


_OWNED_FILES: frozenset[Path] = frozenset(
    {
        Path("manifest.json"),
        *(Path(f"{t}.parquet") for t in SCHEMA_TABLES),
        Path("raw_samples/rtVehiclePosition.pb"),
        Path("raw_samples/rtTripUpdates.pb"),
        Path("raw_samples/station_status.json"),
        Path("raw_samples/station_information.json"),
    }
)
_OWNED_DIRS: frozenset[Path] = frozenset({Path("raw_samples")})


def _validate_owned_destination(out: Path) -> None:
    """Reject an existing destination that is not a directory or holds non-fixture entries."""
    if not out.exists() and not out.is_symlink():
        return
    if out.is_symlink() or not out.is_dir():
        raise SystemExit(f"refusing to overwrite non-directory destination: {out}")
    unexpected: list[str] = []
    for entry in sorted(out.rglob("*")):
        rel = entry.relative_to(out)
        if entry.is_symlink():
            unexpected.append(str(rel))
        elif entry.is_dir():
            if rel not in _OWNED_DIRS:
                unexpected.append(str(rel))
        elif rel not in _OWNED_FILES:
            unexpected.append(str(rel))
    if unexpected:
        raise SystemExit(
            f"refusing to overwrite {out}: contains unexpected entries: {', '.join(unexpected[:5])}"
        )


def _atomic_exchange_dirs(a: Path, b: Path) -> None:
    """Atomically swap two existing directories in one kernel syscall (macOS/Linux)."""
    a_bytes, b_bytes = os.fsencode(a), os.fsencode(b)
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        rc = libc.renamex_np(a_bytes, b_bytes, ctypes.c_uint(0x00000002))  # RENAME_SWAP
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(a), None, str(b))
        return
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if hasattr(libc, "renameat2"):
            at_fdcwd = ctypes.c_int(-100)
            rc = libc.renameat2(at_fdcwd, a_bytes, at_fdcwd, b_bytes, ctypes.c_uint(2))
            if rc != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), str(a), None, str(b))
            return
    raise OSError(f"atomic directory exchange unavailable on {sys.platform}; remove {b} first")


def _publish_staged(staging: Path, out: Path) -> None:
    """Atomically publish staging as out; fail before modifying out if unsafe or unsupported."""
    _validate_owned_destination(out)
    if not out.exists():
        os.rename(staging, out)
        return
    _atomic_exchange_dirs(staging, out)


def _recording_destination(args: argparse.Namespace) -> tuple[str, Path]:
    live = args.mode == "live"
    default_id = f"observed-phl-{datetime.now(TZ):%Y-%m-%d-%H%M%S}" if live else SEED_RECORDING_ID
    recording_id = args.recording_id if args.recording_id is not None else default_id
    if live and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", recording_id):
        raise SystemExit("recording ID must contain lowercase letters, digits and hyphens")
    default_out = Path("tmp") / recording_id if live else SEED_OUT
    out = REPO_ROOT / (args.out if args.out is not None else default_out)
    if live and (
        recording_id == SEED_RECORDING_ID or out.resolve() == (REPO_ROOT / SEED_OUT).resolve()
    ):
        raise SystemExit("use a distinct recording ID and output directory for live capture")
    interval = args.interval if live else 60
    if (
        args.ticks < 1
        or not math.isfinite(interval)
        or interval < 1
        or args.pre_roll_minutes < 0
        or (args.ticks - 1) * interval < 60 * args.pre_roll_minutes
    ):
        raise SystemExit("use a cadence of at least one second and allow a tick after warmup")
    return recording_id, out


def _check_size(staging: Path, recording_id: str, *, live: bool) -> int:
    total = sum(p.stat().st_size for p in staging.rglob("*") if p.is_file())
    if total >= DETECTION_CONFIG.fixture_max_bytes:
        message = f"fixture is {total:,} bytes (budget {DETECTION_CONFIG.fixture_max_bytes:,})"
        if live:
            scratch = REPO_ROOT / "tmp"
            scratch.mkdir(exist_ok=True)
            recovery = Path(tempfile.mkdtemp(prefix="oversize-", dir=scratch)) / recording_id
            shutil.move(staging, recovery)
            message += f". Unpublished capture saved at {recovery}"
        raise SystemExit(message)
    return total


async def record(args: argparse.Namespace) -> Path:
    settings = load_settings()
    recording_id, out = _recording_destination(args)
    live = args.mode == "live"
    _validate_owned_destination(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.staging-", dir=out.parent) as temp:
        # The replay loader discovers manifest.json in immediate child directories.
        staging = Path(temp) / "bundle"
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            gtfs, info, vp, tu, status = await asyncio.gather(
                _get(client, settings.septa_static_gtfs_url),
                _get(client, settings.indego_station_info_url),
                _get(client, settings.septa_vehicles_url),
                _get(client, settings.septa_trip_updates_url),
                _get(client, settings.indego_station_status_url),
            )
            fetched_at = int(time.time())

            raw = staging / "raw_samples"
            raw.mkdir(parents=True)
            (raw / "rtVehiclePosition.pb").write_bytes(trim_gtfs_rt_pb(vp, CURATED_ROUTE_IDS))
            (raw / "rtTripUpdates.pb").write_bytes(trim_gtfs_rt_pb(tu, CURATED_ROUTE_IDS))
            (raw / "station_status.json").write_bytes(_compact_json(status))
            (raw / "station_information.json").write_bytes(_compact_json(info))

            with DatabaseWorker(threads=1) as db:
                counts = await db.run(
                    lambda con: load_static_gtfs(con, gtfs, decode_indego_station_info(info))
                )
                print(f"static GTFS loaded: {counts}", flush=True)
                if live:
                    tick_ts, polls = await _record_live(db, args, settings, client)
                    label, notes = _live_manifest_text(tick_ts, polls, args.interval, settings)
                else:
                    tick_ts, notes = await _record_seed(
                        db, args, gtfs, json.loads(status), recording_id
                    )
                    label = "Philadelphia Weekday AM Rush Hour (Schedule-Seeded)"
                await db.run(lambda con: export_tables_to_parquet(con, staging, compact=live))

        selectable = _selectable_ticks(tick_ts, args.pre_roll_minutes)
        stamp = _local_time(fetched_at)
        manifest = RecordingManifest(
            recording_id=recording_id,
            label=args.label if args.label is not None else label,
            created_at=fetched_at,
            first_selectable_as_of=selectable[0],
            last_selectable_as_of=tick_ts[-1],
            pre_roll_start_as_of=tick_ts[0],
            tick_count=len(tick_ts),
            selectable_tick_count=len(selectable),
            ticks=[
                ManifestTick(tick_closed_at=ts, frame_id=f"{recording_id}:{ts}")
                for ts in selectable
            ],
            gtfs_source=(
                f"SEPTA google_bus.zip {_feed_version(gtfs)} from {settings.septa_static_gtfs_url} "
                f"(fetched {stamp})"
            ),
            indego_source=(
                f"Indego GBFS v2.1 {settings.indego_station_info_url} + "
                f"{settings.indego_station_status_url} (fetched {stamp})"
            ),
            notes=notes,
        )
        text = json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        (staging / "manifest.json").write_text(text)

        total = _check_size(staging, recording_id, live=live)
        _publish_staged(staging, out)
        print(f"wrote {out} ({total:,} bytes, {len(tick_ts)} ticks)")
        return out


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument("--recording-id")
    parser.add_argument("--label", default=None)
    parser.add_argument("--mode", choices=("live", "seed-rush-hour"), default="live")
    parser.add_argument("--ticks", type=int, default=60)
    parser.add_argument("--interval", type=float, default=60.0)
    parser.add_argument("--pre-roll-minutes", type=int, default=30)
    parser.add_argument("--service-date", default="20261207")
    asyncio.run(record(parser.parse_args()))


if __name__ == "__main__":
    main()
