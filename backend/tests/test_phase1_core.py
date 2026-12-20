"""Phase 1 core: DB worker, decoders, static GTFS ETL, atomic ticks, and the committed fixture.

Fully offline: feeds are synthetic bytes or the committed fixtures/rush-hour-phl samples.
"""

import asyncio
import io
import json
import threading
import time
import zipfile
from pathlib import Path

import duckdb
import httpx
import pytest
from google.transit import gtfs_realtime_pb2 as rt

from app.config import DETECTION_CONFIG, Settings
from app.corridors import CURATED_CORRIDORS, CURATED_ROUTE_IDS, CURATED_STOP_IDS
from app.db import (
    OPTIONAL_TABLES,
    SCHEMA_TABLES,
    DatabaseWorker,
    export_tables_to_parquet,
    load_tables_from_parquet,
    open_connection,
)
from app.feeds import (
    FeedFetchOutcome,
    StationInfoRow,
    decode_indego_station_status,
    decode_trip_updates,
    decode_vehicle_positions,
    trim_gtfs_rt_pb,
)
from app.gtfs_etl import build_static_payload, load_static_gtfs
from app.main import app
from app.schemas import (
    CuratedCorridorDef,
    FeedName,
    PollRecord,
    RecordingManifest,
    StaticPayload,
)
from app.tick import FeedFetcher, run_tick

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "rush-hour-phl"
RAW = FIXTURE / "raw_samples"


# --- synthetic feed payloads ------------------------------------------------------------------


def _vehicles_pb(ts: int, entities: tuple[tuple[str, str], ...] = (("0001", "04"),)) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = ts
    for trip_id, route_id in entities:
        v = feed.entity.add(id=trip_id).vehicle
        v.trip.trip_id, v.trip.route_id = trip_id, route_id
        v.position.latitude, v.position.longitude = 39.95, -75.16
        v.timestamp = ts - 3
        v.vehicle.id = f"v{trip_id}"
    return feed.SerializeToString()


def _trip_updates_pb(ts: int) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = ts
    tu = feed.entity.add(id="t1").trip_update
    tu.trip.trip_id, tu.trip.route_id = "0001", "21"
    tu.timestamp = ts - 2
    for seq, stop_id in enumerate(("421", "not-curated"), start=1):
        stu = tu.stop_time_update.add(stop_sequence=seq, stop_id=stop_id)
        stu.arrival.time = ts + 60 * seq
    return feed.SerializeToString()


def _station_status_json(ts: int) -> bytes:
    station = {
        "station_id": "s1",
        "num_bikes_available": 5,
        "num_docks_available": 10,
        "is_installed": True,
        "is_renting": True,
        "is_returning": True,
        "last_reported": ts - 10,
        "num_bikes_available_types": {"classic": 3, "smart": 0, "electric": 2},
    }
    return json.dumps({"last_updated": ts, "data": {"stations": [station]}}).encode()


def _scalar(con: duckdb.DuckDBPyConnection, sql: str) -> object:
    row = con.execute(sql).fetchone()
    assert row is not None
    return row[0]


def _counts(db: DatabaseWorker) -> dict[str, object]:
    return db.run_sync(
        lambda con: {t: _scalar(con, f"SELECT count(*) FROM {t}") for t in SCHEMA_TABLES}
    )


# --- 1. DatabaseWorker keeps the event loop free ----------------------------------------------


def test_database_worker_does_not_block_event_loop():
    started, release = threading.Event(), threading.Event()
    fetch_cancelled = asyncio.Event()

    def blocking_job(con: duckdb.DuckDBPyConnection) -> object:
        started.set()
        release.wait(timeout=5)
        return _scalar(con, "SELECT 42")

    async def slow_fetch() -> FeedFetchOutcome:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            fetch_cancelled.set()
            raise
        raise AssertionError("unreachable")

    async def scenario(db: DatabaseWorker) -> None:
        job = asyncio.create_task(db.run(blocking_job))
        assert await asyncio.to_thread(started.wait, 5)

        t0 = time.perf_counter()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert time.perf_counter() - t0 < 1.0

        # The tick's fetch phase times out on the loop while the DB job still holds the worker.
        tick = asyncio.create_task(
            run_tick(
                db,
                fetchers={f: slow_fetch for f in ("vehicles", "trip_updates", "station_status")},
                timeout_s=0.05,
                clock=lambda: 1000.0,
                tick_id="t-blocked",
            )
        )
        await asyncio.wait_for(fetch_cancelled.wait(), timeout=1.0)
        assert not job.done() and not tick.done()

        release.set()
        assert await job == 42
        result = await tick
        assert [p.error_code for p in result.polls] == ["timeout"] * 3

    with DatabaseWorker() as db:
        try:
            asyncio.run(scenario(db))
        finally:
            release.set()


# --- 2. Decoders on the committed raw samples -------------------------------------------------


def test_decode_vehicle_positions_raw_sample():
    decoded = decode_vehicle_positions((RAW / "rtVehiclePosition.pb").read_bytes())
    assert isinstance(decoded.header_ts, int)
    assert decoded.rows
    assert {r.route_id for r in decoded.rows} <= CURATED_ROUTE_IDS


def test_decode_trip_updates_raw_sample_scopes_stops():
    raw = (RAW / "rtTripUpdates.pb").read_bytes()
    decoded = decode_trip_updates(raw, CURATED_STOP_IDS)
    assert isinstance(decoded.header_ts, int)
    assert decoded.trip_rows
    assert decoded.stop_time_rows
    assert {r.stop_id for r in decoded.stop_time_rows} <= CURATED_STOP_IDS

    one_stop = {decoded.stop_time_rows[0].stop_id}
    narrowed = decode_trip_updates(raw, one_stop)
    assert narrowed.stop_time_rows
    assert {r.stop_id for r in narrowed.stop_time_rows} == one_stop
    assert narrowed.trip_rows == decoded.trip_rows


def test_decode_indego_station_status_raw_sample():
    decoded = decode_indego_station_status((RAW / "station_status.json").read_bytes())
    assert isinstance(decoded.header_ts, int)
    assert isinstance(decoded.max_entity_ts, int)
    assert len(decoded.rows) > 300
    assert all(
        r.classic_bikes_available + r.ebikes_available == r.num_bikes_available
        for r in decoded.rows
    )


def test_decode_indego_vehicle_types_fallback():
    station = {
        "station_id": 7,
        "num_bikes_available": 6,
        "num_docks_available": 4,
        "is_installed": 1,
        "is_renting": 1,
        "is_returning": 0,
        "last_reported": 990,
        "vehicle_types_available": [
            {"vehicle_type_id": "classic_bike", "count": 2},
            {"vehicle_type_id": "ebike", "count": 4},
        ],
    }
    raw = json.dumps({"last_updated": 1000, "data": {"stations": [station]}}).encode()
    decoded = decode_indego_station_status(raw)
    assert (decoded.header_ts, decoded.max_entity_ts) == (1000, 990)
    row = decoded.rows[0]
    assert row.station_id == "7"
    assert (row.classic_bikes_available, row.ebikes_available) == (2, 4)
    assert (row.is_installed, row.is_returning) == (True, False)


def test_trim_gtfs_rt_pb_round_trip():
    raw = _vehicles_pb(500, (("0001", "21"), ("0002", "999"), ("0003", "999")))
    trimmed = decode_vehicle_positions(trim_gtfs_rt_pb(raw, {"21"}))
    assert trimmed.header_ts == 500
    assert [r.trip_id for r in trimmed.rows] == ["0001"]

    kept = decode_vehicle_positions(trim_gtfs_rt_pb(raw, {"21"}, trip_ids={"0003"}))
    assert [r.trip_id for r in kept.rows] == ["0001", "0003"]
    assert decode_vehicle_positions(trim_gtfs_rt_pb(raw, set())).rows == []


# --- 3. Static GTFS ETL on a synthetic nested google_bus.zip ----------------------------------

_GTFS = {
    "routes.txt": "route_id,route_short_name,route_long_name,route_type\n"
    "04,4,Broad St,3\n05,5,Other,3\n",
    "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\n"
    "0042,Broad & Erie,39.95123456,-75.16123456\n"
    "0043,Broad & Ontario,39.96,-75.16\n"
    "0050,Broad & Tioga,39.97,-75.16\n"
    "0099,No Coords,,\n",
    "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
    "start_date,end_date\n1,1,1,1,1,1,0,0,20261122,20270220\n",
    "calendar_dates.txt": "service_id,date,exception_type\n1,20261225,2\n",
    "trips.txt": "route_id,service_id,trip_id,direction_id,block_id\n"
    "04,1,0001,0,0111\n05,1,0002,1,0112\n",
    "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
    "0001,24:50:00,24:50:00,0042,1\n"
    "0001,25:00:00,25:00:30,0050,2\n"
    "0001,25:10:00,25:15:30,0043,3\n"
    "0002,08:00:00,08:00:00,0042,1\n"
    "0002,08:05:00,08:05:00,0050,2\n",
}
_TEST_CORRIDOR = CuratedCorridorDef(
    corridor_id="test",
    name="Test",
    description="synthetic",
    route_ids=("04",),
    stop_ids=("0042", "0043", "0099"),
)
_STATIONS = [
    StationInfoRow("near", "Near 0042", 39.9521, -75.1612, 20),  # ~97 m from 0042
    StationInfoRow("far", "Far away", 39.9555, -75.1612, 15),  # ~475 m from 0042 / 0043
]


def _nested_gtfs_zip() -> bytes:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        for name, text in _GTFS.items():
            z.writestr(name, text)
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as z:
        z.writestr("google_bus.zip", inner.getvalue())
    return outer.getvalue()


def test_load_static_gtfs_synthetic_nested_zip():
    con = open_connection()
    counts = load_static_gtfs(con, _nested_gtfs_zip(), _STATIONS, corridors=[_TEST_CORRIDOR])
    assert counts["stops"] == 3 and counts["routes"] == 2 and counts["trip_spans"] == 2

    assert con.execute(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'stops' AND column_name = 'stop_id'"
    ).fetchone() == ("VARCHAR",)
    assert sorted(r[0] for r in con.execute("SELECT stop_id FROM stops").fetchall()) == [
        "0042",
        "0043",
        "0050",
    ]
    assert con.execute("SELECT * FROM trip_spans WHERE trip_id = '0001'").fetchone() == (
        "0001",
        "1",
        "04",
        0,
        "0111",
        89400,
        90930,
    )
    assert con.execute(
        "SELECT corridor_id, trip_id, route_id, stop_id FROM curated_stop_times "
        "ORDER BY stop_sequence"
    ).fetchall() == [("test", "0001", "04", "0042"), ("test", "0001", "04", "0043")]

    adjacency = con.execute("SELECT * FROM stop_station_adjacency").fetchall()
    assert [(c, s, st) for c, s, st, _ in adjacency] == [("test", "0042", "near")]
    assert adjacency[0][3] <= DETECTION_CONFIG.adjacency_radius_m

    payload = build_static_payload(con, corridors=[_TEST_CORRIDOR])
    assert isinstance(payload, StaticPayload)
    assert payload == build_static_payload(con, corridors=[_TEST_CORRIDOR])
    stop = next(s for s in payload.stops if s.stop_id == "0042")
    assert (stop.lat, stop.lon) == (39.9512, -75.1612)
    assert [s.stop_id for s in payload.stops] == ["0042", "0043"]
    (corridor,) = payload.corridors
    assert corridor.station_ids == ["near"]
    assert corridor.coordinates == [[-75.1612, 39.9512], [-75.16, 39.96]]
    assert {s.station_id: s.corridor_ids for s in payload.stations} == {
        "far": [],
        "near": ["test"],
    }


# --- 4. run_tick commits atomically -----------------------------------------------------------


def test_run_tick_commits_successes_and_drops_late_feed():
    late_completed = False

    async def vehicles() -> FeedFetchOutcome:
        return FeedFetchOutcome("vehicles", 1000, 1001, 200, True, None, _vehicles_pb(995))

    async def station_status() -> FeedFetchOutcome:
        return FeedFetchOutcome(
            "station_status", 1000, 1002, 200, True, None, _station_status_json(996)
        )

    async def trip_updates() -> FeedFetchOutcome:
        nonlocal late_completed
        await asyncio.sleep(0.15)
        late_completed = True
        return FeedFetchOutcome("trip_updates", 1000, 1004, 200, True, None, _trip_updates_pb(997))

    fetchers: dict[FeedName, FeedFetcher] = {
        "vehicles": vehicles,
        "trip_updates": trip_updates,
        "station_status": station_status,
    }

    async def scenario(db: DatabaseWorker):
        result = await run_tick(
            db, fetchers=fetchers, timeout_s=0.05, clock=lambda: 1003.0, tick_id="tick-a"
        )
        await asyncio.sleep(0.2)
        return result

    with DatabaseWorker() as db:
        tick_id, tick_closed_at, polls = asyncio.run(scenario(db))
        assert tick_id == "tick-a"
        assert all(isinstance(p, PollRecord) for p in polls)
        by_feed = {p.feed: p for p in polls}
        assert by_feed["vehicles"].ok and by_feed["station_status"].ok
        assert not by_feed["trip_updates"].ok
        assert by_feed["trip_updates"].error_code == "timeout"
        assert by_feed["vehicles"].header_ts == 995
        assert by_feed["station_status"].entity_count == 1
        assert tick_closed_at >= max(
            by_feed[f].completed_at for f in ("vehicles", "station_status")
        )
        assert not late_completed

        counts = _counts(db)
        assert counts["ticks"] == 1 and counts["polls"] == 3
        assert counts["vehicle_positions"] == 1 and counts["station_status"] == 1
        assert counts["trip_updates"] == 0 and counts["stop_time_updates"] == 0
        assert db.run_sync(
            lambda con: con.execute(
                "SELECT (SELECT received_at FROM vehicle_positions), "
                "(SELECT received_at FROM station_status), (SELECT tick_closed_at FROM ticks)"
            ).fetchone()
        ) == (1001, 1002, 1003)

        # Same tick_id again: the ticks PK fails and nothing from the second tick lands.
        with pytest.raises(duckdb.ConstraintException):
            asyncio.run(
                run_tick(
                    db, fetchers=fetchers, timeout_s=1.0, clock=lambda: 2000.0, tick_id="tick-a"
                )
            )
        assert _counts(db) == counts


# --- 5. Committed fixture bundle --------------------------------------------------------------


@pytest.fixture(scope="module")
def fixture_con() -> duckdb.DuckDBPyConnection:
    con = open_connection(threads=1)
    load_tables_from_parquet(con, FIXTURE)
    return con


def test_fixture_manifest():
    manifest = RecordingManifest.model_validate_json((FIXTURE / "manifest.json").read_text())
    assert manifest.tick_count == 60
    assert manifest.selectable_tick_count == 30
    assert manifest.first_selectable_as_of - manifest.pre_roll_start_as_of == 1800
    assert manifest.last_selectable_as_of - manifest.first_selectable_as_of == 29 * 60
    assert len(manifest.ticks) == 30
    assert manifest.ticks[0].tick_closed_at == manifest.first_selectable_as_of
    assert manifest.ticks[-1].tick_closed_at == manifest.last_selectable_as_of
    assert all(t.frame_id == f"{manifest.recording_id}:{t.tick_closed_at}" for t in manifest.ticks)


def test_fixture_loads_and_fits_budget(fixture_con: duckdb.DuckDBPyConnection):
    con = fixture_con
    assert _scalar(con, "SELECT count(*) FROM ticks") == 60
    assert _scalar(con, "SELECT count(*) FROM polls") == 180
    corridor_ids = {c.corridor_id for c in CURATED_CORRIDORS}
    for table in ("curated_stop_times", "stop_station_adjacency"):
        found = {r[0] for r in con.execute(f"SELECT DISTINCT corridor_id FROM {table}").fetchall()}
        assert found == corridor_ids, table
    assert len(build_static_payload(con).corridors) == 4

    timestamp_cols = (
        "SELECT count(*) FROM information_schema.columns WHERE data_type LIKE 'TIMESTAMP%'"
    )
    assert _scalar(con, timestamp_cols) == 0
    for table in SCHEMA_TABLES:
        path = FIXTURE / f"{table}.parquet"
        if table in OPTIONAL_TABLES:
            assert not path.exists()
            assert _scalar(con, f"SELECT count(*) FROM {table}") == 0
            continue
        types = [
            r[1] for r in con.execute(f"DESCRIBE SELECT * FROM '{path}'").fetchall()
        ]
        assert not any(t.startswith("TIMESTAMP") for t in types), table

    total = sum(p.stat().st_size for p in FIXTURE.rglob("*") if p.is_file())
    assert total < DETECTION_CONFIG.fixture_max_bytes


def test_fixture_reexport_is_deterministic(fixture_con: duckdb.DuckDBPyConnection, tmp_path: Path):
    first = export_tables_to_parquet(fixture_con, tmp_path / "a")
    second = export_tables_to_parquet(fixture_con, tmp_path / "b")
    for table in SCHEMA_TABLES:
        assert first[table].read_bytes() == second[table].read_bytes(), table
    reloaded = open_connection()
    assert load_tables_from_parquet(reloaded, tmp_path / "a") == load_tables_from_parquet(
        open_connection(), FIXTURE
    )


def test_static_payload_uses_scheduled_stop_routes(fixture_con: duckdb.DuckDBPyConnection):
    payload = build_static_payload(fixture_con)
    stop_15229 = next(s for s in payload.stops if s.stop_id == "15229")
    assert stop_15229.route_ids == ["40"]


def test_run_tick_http_path_enforces_wall_clock_deadline():
    class SlowStream(httpx.AsyncByteStream):
        def __init__(self, body: bytes) -> None:
            self._body = body

        async def __aiter__(self):
            for _ in range(6):
                await asyncio.sleep(0.04)
                yield self._body[:1]
            yield self._body[1:]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tu":
            return httpx.Response(200, stream=SlowStream(_trip_updates_pb(997)))
        if request.url.path == "/vp":
            return httpx.Response(200, content=_vehicles_pb(995))
        return httpx.Response(200, content=_station_status_json(996))

    settings = Settings(
        septa_vehicles_url="http://mock/vp",
        septa_trip_updates_url="http://mock/tu",
        indego_station_status_url="http://mock/gbfs",
    )

    async def scenario(db: DatabaseWorker):
        t0 = time.perf_counter()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await run_tick(
                db,
                settings=settings,
                client=client,
                timeout_s=0.10,
                clock=lambda: 1005.0,
                tick_id="tick-http-slow",
            )
        return time.perf_counter() - t0, result

    with DatabaseWorker() as db:
        elapsed, result = asyncio.run(scenario(db))
        assert elapsed < 0.22
        by_feed = {p.feed: p for p in result.polls}
        assert by_feed["vehicles"].ok and by_feed["station_status"].ok
        assert not by_feed["trip_updates"].ok and by_feed["trip_updates"].error_code == "timeout"
        assert _counts(db)["trip_updates"] == 0


def test_decoders_reject_empty_or_malformed_but_keep_valid_empty():
    valid_empty_pb = rt.FeedMessage()
    valid_empty_pb.header.gtfs_realtime_version = "2.0"
    valid_empty_pb.header.timestamp = 500
    valid_empty_gbfs = json.dumps({"last_updated": 501, "data": {"stations": []}}).encode()

    async def make_outcome(feed: FeedName, payload: bytes) -> FeedFetchOutcome:
        return FeedFetchOutcome(feed, 500, 502, 200, True, None, payload)

    with DatabaseWorker() as db:
        bad = asyncio.run(
            run_tick(
                db,
                fetchers={
                    "vehicles": lambda: make_outcome("vehicles", b""),
                    "trip_updates": lambda: make_outcome("trip_updates", b""),
                    "station_status": lambda: make_outcome("station_status", b"{}"),
                },
                clock=lambda: 503.0,
                tick_id="tick-bad",
            )
        )
        assert [(p.ok, p.error_code) for p in bad.polls] == [(False, "decode_error")] * 3

        good_empty = asyncio.run(
            run_tick(
                db,
                fetchers={
                    "vehicles": lambda: make_outcome("vehicles", valid_empty_pb.SerializeToString()),
                    "trip_updates": lambda: make_outcome(
                        "trip_updates", valid_empty_pb.SerializeToString()
                    ),
                    "station_status": lambda: make_outcome("station_status", valid_empty_gbfs),
                },
                clock=lambda: 504.0,
                tick_id="tick-empty-ok",
            )
        )
        assert [(p.ok, p.entity_count) for p in good_empty.polls] == [(True, 0)] * 3


def test_load_tables_from_parquet_is_atomic_and_requires_all_files(tmp_path: Path):
    con = open_connection(threads=1)
    load_tables_from_parquet(con, FIXTURE)
    before = {t: _scalar(con, f"SELECT count(*) FROM {t}") for t in SCHEMA_TABLES}

    # Missing file fails before modifying any table.
    with pytest.raises(FileNotFoundError):
        load_tables_from_parquet(con, tmp_path)
    assert {t: _scalar(con, f"SELECT count(*) FROM {t}") for t in SCHEMA_TABLES} == before

    # Corrupt Parquet rolls back the whole transaction.
    export_tables_to_parquet(con, tmp_path)
    (tmp_path / "polls.parquet").write_bytes(b"not-parquet")
    with pytest.raises(duckdb.Error):
        load_tables_from_parquet(con, tmp_path)
    assert {t: _scalar(con, f"SELECT count(*) FROM {t}") for t in SCHEMA_TABLES} == before


def test_run_tick_enforces_deadline_when_fetcher_swallows_cancel():
    async def ok_vp() -> FeedFetchOutcome:
        return FeedFetchOutcome("vehicles", 1000, 1001, 200, True, None, _vehicles_pb(995))

    async def ok_ss() -> FeedFetchOutcome:
        return FeedFetchOutcome(
            "station_status", 1000, 1001, 200, True, None, _station_status_json(996)
        )

    async def scenario(db: DatabaseWorker):
        release_fetch = asyncio.Event()
        cancelled_fetch: asyncio.Future[asyncio.Task[FeedFetchOutcome]] = (
            asyncio.get_running_loop().create_future()
        )

        async def stubborn() -> FeedFetchOutcome:
            try:
                await release_fetch.wait()
            except asyncio.CancelledError:
                fetch_task = asyncio.current_task()
                assert fetch_task is not None
                cancelled_fetch.set_result(fetch_task)
                await release_fetch.wait()
            return FeedFetchOutcome(
                "trip_updates", 1000, 1004, 200, True, None, _trip_updates_pb(997)
            )

        async with asyncio.timeout(5.0) as guard:
            try:
                result = await run_tick(
                    db,
                    fetchers={"vehicles": ok_vp, "trip_updates": stubborn, "station_status": ok_ss},
                    timeout_s=0.04,
                    clock=lambda: 1002.0,
                    tick_id="tick-stubborn",
                )
                fetch_task = await cancelled_fetch
                assert not fetch_task.done()
            finally:
                release_fetch.set()
            assert (await fetch_task).ok
        assert not guard.expired()
        return result

    with DatabaseWorker() as db:
        result = asyncio.run(scenario(db))
        by_feed = {p.feed: p for p in result.polls}
        assert not by_feed["trip_updates"].ok and by_feed["trip_updates"].error_code == "timeout"
        counts = _counts(db)
        assert counts["trip_updates"] == counts["stop_time_updates"] == 0


def test_run_tick_caller_cancel_cancels_child_fetches():
    child_cancelled = asyncio.Event()
    unhandled: list[dict[str, object]] = []

    async def slow_and_fail_on_cancel() -> FeedFetchOutcome:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            child_cancelled.set()
            raise RuntimeError("cleanup boom") from None
        raise AssertionError("unreachable")

    async def scenario(db: DatabaseWorker) -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        task = asyncio.create_task(
            run_tick(
                db,
                fetchers={
                    "vehicles": slow_and_fail_on_cancel,
                    "trip_updates": slow_and_fail_on_cancel,
                    "station_status": slow_and_fail_on_cancel,
                },
                timeout_s=5.0,
                clock=lambda: 1000.0,
                tick_id="tick-caller-cancel",
            )
        )
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(child_cancelled.wait(), timeout=1.0)
        await asyncio.sleep(0.02)

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))
        assert unhandled == []
        assert _counts(db)["ticks"] == 0


def test_record_fixture_publish_guards_unrelated_files_and_swaps_atomically(tmp_path: Path):
    import scripts.record_fixture as rf

    # Rejects destination containing unrelated files without modifying them.
    dest = tmp_path / "bundle"
    dest.mkdir()
    keep = dest / "keep.txt"
    keep.write_text("do not delete")
    staging = tmp_path / ".staging" / "bundle"
    staging.mkdir(parents=True)
    (staging / "manifest.json").write_text("{}")

    with pytest.raises(SystemExit):
        rf._publish_staged(staging, dest)
    assert keep.read_text() == "do not delete"

    # Atomically replaces an existing owned fixture directory.
    keep.unlink()
    (dest / "manifest.json").write_text('{"version": 1}')
    (staging / "manifest.json").write_text('{"version": 2}')
    rf._publish_staged(staging, dest)
    assert (dest / "manifest.json").read_text() == '{"version": 2}'
    assert (staging / "manifest.json").read_text() == '{"version": 1}'


@pytest.mark.parametrize("compact", [False, True])
def test_parquet_export_order_independent_for_tied_rows(tmp_path: Path, compact: bool):
    rows = [
        ("t1", "p1", 100, "tripA", "21", 0, "20261207", "SCHEDULED", "v1", 95, 10),
        ("t1", "p1", 100, "tripA", "21", 0, "20261207", "SCHEDULED", "v1", 95, 90),
    ]
    con_a, con_b = open_connection(threads=1), open_connection(threads=1)
    sql = "INSERT INTO trip_updates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    con_a.executemany(sql, rows)
    con_b.executemany(sql, list(reversed(rows)))
    a = export_tables_to_parquet(con_a, tmp_path / "a", tables=("trip_updates",), compact=compact)
    b = export_tables_to_parquet(con_b, tmp_path / "b", tables=("trip_updates",), compact=compact)
    assert a["trip_updates"].read_bytes() == b["trip_updates"].read_bytes()
