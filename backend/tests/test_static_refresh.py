"""Offline tests for refreshing Philadelphia static data while live ticks keep running."""

import asyncio
import contextlib
import io
import threading
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx
import pytest
from google.transit import gtfs_realtime_pb2 as rt

from app import main, static_refresh
from app.config import Settings
from app.db import DatabaseWorker
from app.feeds import FeedFetchOutcome, StationInfoRow
from app.schemas import FeedName, StaticPayload
from app.static_refresh import StaticSnapshot, default_static_initializer, run_static_refresh

NOW = int(datetime(2026, 12, 11, 13, tzinfo=UTC).timestamp())


def _gtfs(trip: str) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "routes.txt", "route_id,route_short_name,route_long_name,route_type\n21,21,Market,3\n"
        )
        archive.writestr(
            "stops.txt",
            "stop_id,stop_name,stop_lat,stop_lon\n421,First,39.95,-75.16\n598,Next,39.952,-75.16\n",
        )
        archive.writestr(
            "calendar_dates.txt", "service_id,date,exception_type\nweekday,20261211,1\n"
        )
        archive.writestr(
            "trips.txt",
            f"route_id,service_id,trip_id,direction_id,block_id\n21,weekday,{trip},0,1\n",
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            f"{trip},07:50:00,07:50:00,421,1\n{trip},08:15:00,08:15:00,598,2\n",
        )
    return data.getvalue()


def _station_info(name: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": {
                "stations": [
                    {
                        "station_id": "dock",
                        "name": name,
                        "lat": 39.95,
                        "lon": -75.16,
                        "capacity": 15,
                    }
                ]
            }
        },
    )


def _septa_rt(feed: FeedName, timestamp: int) -> FeedFetchOutcome:
    msg = rt.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = timestamp
    entity = msg.entity.add(id="bus")
    if feed == "vehicles":
        entity.vehicle.vehicle.id = "bus"
        entity.vehicle.trip.trip_id = "next"
        entity.vehicle.trip.route_id = "21"
        entity.vehicle.timestamp = timestamp
    else:
        entity.trip_update.trip.trip_id = "next"
        entity.trip_update.timestamp = timestamp
    return FeedFetchOutcome(feed, timestamp, timestamp, 200, True, None, msg.SerializeToString())


def test_mismatched_tick_refreshes_live_geometry_without_blocking_ticks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(static_refresh, "STATIC_MISMATCH_COOLDOWN_S", 0)
    cfg = Settings(mode="live", fixtures_dir=tmp_path, default_recording_id="")

    async def scenario() -> None:
        refresh_entered = asyncio.Event()
        finish_refresh = threading.Event()
        loop = asyncio.get_running_loop()
        attempt = 0
        timestamp = NOW
        prepare = static_refresh._prepare_static

        def paused_prepare(
            directory: Path, gtfs: bytes, stations: list[StationInfoRow], settings: Settings
        ) -> StaticSnapshot:
            if stations[0].name == "Moved dock":
                loop.call_soon_threadsafe(refresh_entered.set)
                assert finish_refresh.wait(5)
            return prepare(directory, gtfs, stations, settings)

        def requested(request: httpx.Request) -> httpx.Response:
            nonlocal attempt
            if str(request.url) == cfg.indego_station_info_url:
                attempt += 1
                return _station_info("First dock" if attempt == 1 else "Moved dock")
            return httpx.Response(200, content=_gtfs("first" if attempt == 1 else "next"))

        monkeypatch.setattr(static_refresh, "_prepare_static", paused_prepare)
        async with httpx.AsyncClient(transport=httpx.MockTransport(requested)) as upstream:

            async def initialize(
                db: DatabaseWorker, cfg: Settings, _: httpx.AsyncClient
            ) -> tuple[StaticSnapshot, float | None]:
                return await default_static_initializer(db, cfg, upstream)

            async def vehicles() -> FeedFetchOutcome:
                return _septa_rt("vehicles", timestamp)

            async def trips() -> FeedFetchOutcome:
                return _septa_rt("trip_updates", timestamp)

            async def stations() -> FeedFetchOutcome:
                return FeedFetchOutcome(
                    "station_status", timestamp, timestamp, 503, False, "http_503", None
                )

            monkeypatch.setattr(main, "default_static_initializer", initialize)
            app = main.create_app(
                cfg,
                start_poller=False,
                clock=lambda: timestamp,
                fetchers={"vehicles": vehicles, "trip_updates": trips, "station_status": stations},
            )
            transport = httpx.ASGITransport(app=app)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://test") as client,
            ):
                async with asyncio.timeout(5):
                    while (first := await client.get("/api/static")).status_code == 404:
                        await asyncio.sleep(0.01)
                assert first.json()["stations"][0]["name"] == "First dock"
                etag = first.headers["etag"]
                assert first.headers["cache-control"] == "no-cache"

                poller = app.state.runtime.poller
                mismatch = await poller.poll_once()
                assert mismatch.gate_status["static_match"] == "schedule_mismatch"
                try:
                    await asyncio.wait_for(refresh_entered.wait(), timeout=3)
                    timestamp += 60
                    another_tick = await asyncio.wait_for(poller.poll_once(), timeout=3)
                    assert another_tick.as_of == timestamp
                    cached = await client.get("/api/static", headers={"If-None-Match": f"W/{etag}"})
                    assert cached.status_code == 304 and cached.content == b""
                    assert attempt == 2
                finally:
                    finish_refresh.set()

                async with asyncio.timeout(5):
                    while (
                        updated := await client.get("/api/static", headers={"If-None-Match": etag})
                    ).status_code == 304:
                        await asyncio.sleep(0.01)
                assert updated.status_code == 200 and updated.headers["etag"] != etag
                assert updated.json()["stations"][0]["name"] == "Moved dock"
                timestamp += 60
                recovered = await poller.poll_once()
                assert recovered.gate_status["static_match"] == "ok"
                assert attempt == 2

    asyncio.run(scenario())


def test_invalid_upstream_and_failed_atomic_install_keep_last_good(
    monkeypatch: pytest.MonkeyPatch,
):
    cfg = Settings()

    async def scenario() -> None:
        calls: list[str] = []
        empty_stations = False
        fallback_trip = "backup"

        def requested(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            calls.append(url)
            if url == cfg.indego_station_info_url:
                if empty_stations:
                    return httpx.Response(200, json={"data": {"stations": []}})
                return _station_info(fallback_trip)
            if url == cfg.septa_static_gtfs_url:
                return httpx.Response(200, content=b"invalid zip")
            return httpx.Response(200, content=_gtfs(fallback_trip))

        def trips(con: duckdb.DuckDBPyConnection) -> list[tuple[str]]:
            return con.execute("SELECT trip_id FROM trip_spans").fetchall()

        async with (
            DatabaseWorker() as db,
            httpx.AsyncClient(transport=httpx.MockTransport(requested)) as client,
        ):
            snapshot, _ = await default_static_initializer(db, cfg, client)
            assert StaticPayload.model_validate_json(snapshot.body).stations[0].name == "backup"
            assert calls == [
                cfg.indego_station_info_url,
                cfg.septa_static_gtfs_url,
                cfg.septa_static_gtfs_fallback_url,
            ]
            assert await db.run(trips) == [("backup",)]
            await db.run(lambda con: con.execute("INSERT INTO ticks VALUES ('live', 123)"))

            empty_stations = True
            with pytest.raises(ValueError, match="empty or invalid"):
                await default_static_initializer(db, cfg, client)
            assert await db.run(trips) == [("backup",)]

            empty_stations = False
            fallback_trip = "replacement"
            install = static_refresh._install_static

            def corrupt_install(con: duckdb.DuckDBPyConnection, directory: Path) -> float | None:
                (directory / "stop_station_adjacency.parquet").write_bytes(b"invalid parquet")
                return install(con, directory)

            monkeypatch.setattr(static_refresh, "_install_static", corrupt_install)
            with pytest.raises(duckdb.Error):
                await default_static_initializer(db, cfg, client)
            assert await db.run(trips) == [("backup",)]
            assert await db.run(lambda con: con.execute("SELECT * FROM ticks").fetchall()) == [
                ("live", 123)
            ]
            assert await db.run(
                lambda con: con.execute("SELECT name FROM station_information").fetchall()
            ) == [("backup",)]

    asyncio.run(scenario())


def test_refresh_retries_with_capped_backoff_then_resumes_periodic_refresh(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(static_refresh, "STATIC_RETRY_INITIAL_S", 0.001)
    monkeypatch.setattr(static_refresh, "STATIC_RETRY_MAX_S", 0.002)
    monkeypatch.setattr(static_refresh, "STATIC_REFRESH_INTERVAL_S", 0.01)
    monkeypatch.setattr(static_refresh, "STATIC_MISMATCH_COOLDOWN_S", 3600)

    async def scenario() -> None:
        progression = asyncio.Event()
        attempts = 0

        async def refresh() -> None:
            nonlocal attempts
            attempts += 1
            if attempts <= 3:
                raise httpx.ConnectError("offline")
            if attempts == 5:
                progression.set()

        task = asyncio.create_task(run_static_refresh(refresh, asyncio.Event()))
        try:
            await asyncio.wait_for(progression.wait(), timeout=3)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert [r.getMessage() for r in caplog.records] == [
        f"live static refresh failed; retrying in {delay}s" for delay in (0.001, 0.002, 0.002)
    ]


def test_mismatch_requests_wait_for_cooldown(monkeypatch: pytest.MonkeyPatch):
    cooldown = 0.03
    monkeypatch.setattr(static_refresh, "STATIC_MISMATCH_COOLDOWN_S", cooldown)

    async def scenario() -> None:
        first, second, mismatch = asyncio.Event(), asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        attempts: list[float] = []

        async def refresh() -> None:
            attempts.append(loop.time())
            (first if len(attempts) == 1 else second).set()

        task = asyncio.create_task(run_static_refresh(refresh, mismatch))
        try:
            await asyncio.wait_for(first.wait(), timeout=3)
            mismatch.set()
            mismatch.set()
            await asyncio.wait_for(second.wait(), timeout=3)
            assert attempts[1] - attempts[0] >= cooldown
            assert not mismatch.is_set()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_cancel_waits_for_staging_before_removing_files(monkeypatch: pytest.MonkeyPatch):
    cfg = Settings()
    release = threading.Event()
    staged_paths: list[Path] = []

    async def scenario() -> None:
        preparing = asyncio.Event()
        loop = asyncio.get_running_loop()

        def paused_prepare(
            directory: Path, _: bytes, __: list[StationInfoRow], ___: Settings
        ) -> StaticSnapshot:
            staged_paths.append(directory)
            loop.call_soon_threadsafe(preparing.set)
            assert release.wait(5)
            assert directory.is_dir()
            return StaticSnapshot(b"{}", '"unused"')

        def requested(request: httpx.Request) -> httpx.Response:
            if str(request.url) == cfg.indego_station_info_url:
                return _station_info("Dock")
            return httpx.Response(200, content=_gtfs("unused"))

        monkeypatch.setattr(static_refresh, "_prepare_static", paused_prepare)
        async with (
            DatabaseWorker() as db,
            httpx.AsyncClient(transport=httpx.MockTransport(requested)) as client,
        ):
            task = asyncio.create_task(default_static_initializer(db, cfg, client))
            try:
                await asyncio.wait_for(preparing.wait(), timeout=3)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
                assert staged_paths[0].is_dir()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not staged_paths[0].exists()
            assert (
                await db.run(lambda con: con.execute("SELECT * FROM trip_spans").fetchall()) == []
            )

    asyncio.run(scenario())
