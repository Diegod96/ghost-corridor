"""Offline tests for SEPTA GTFS-RT service alerts: decoding, persistence, API and replay."""

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from google.transit import gtfs_realtime_pb2 as rt

from app import replay_export
from app.config import Settings, load_settings
from app.db import (
    DatabaseWorker,
    export_tables_to_parquet,
    load_tables_from_parquet,
    open_connection,
)
from app.detector import compute_frame
from app.feeds import FeedFetchOutcome, decode_service_alerts
from app.main import create_app
from app.schemas import (
    CorridorFrame,
    FeedHealthStatus,
    FeedName,
    RecordingManifest,
    ServiceAlertsPayload,
)
from app.service_alerts import (
    active_alerts_payload,
    alert_feed_health,
    alerts_for_frame,
    next_alert_feed,
)
from app.tick import FeedFetcher, run_tick

REPO_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
RUSH_FIXTURE = REPO_FIXTURES / "rush-hour-phl"
OBSERVED_FIXTURE = REPO_FIXTURES / "observed-phl-2026-12-11-pm"


def _translation(translated: Any, text: str, language: str) -> None:
    translation = translated.translation.add()
    translation.text = text
    translation.language = language


def _service_alerts_pb(header_ts: int) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = header_ts

    detour = feed.entity.add(id="detour-21-42").alert
    _translation(detour.header_text, "Desvío 21/42", "es")
    _translation(detour.header_text, "Route 21/42 detour", "en")
    _translation(detour.description_text, "Use Market St", "en")
    _translation(detour.url, "https://example.test/detour", "en")
    period = detour.active_period.add()
    period.start = header_ts - 60
    period.end = header_ts + 600
    detour.cause = rt.Alert.CONSTRUCTION
    detour.effect = rt.Alert.DETOUR
    detour.severity_level = rt.Alert.WARNING
    detour.informed_entity.add().route_id = "21"
    detour.informed_entity.add().route_id = "42"

    stop = feed.entity.add(id="stop-421").alert
    _translation(stop.header_text, "Stop 421 closed", "en")
    stop.cause = rt.Alert.MAINTENANCE
    stop.effect = rt.Alert.NO_SERVICE
    stop.severity_level = rt.Alert.SEVERE
    stop.informed_entity.add().stop_id = "421"

    broad = feed.entity.add(id="broad-4").alert
    _translation(broad.header_text, "Route 4 delays", "en")
    period = broad.active_period.add()
    period.start = header_ts - 10
    period.end = header_ts + 120
    broad.effect = rt.Alert.SIGNIFICANT_DELAYS
    broad.severity_level = rt.Alert.INFO
    broad.informed_entity.add().trip.route_id = "4"
    broad.informed_entity[-1].trip.trip_id = "trip-1"

    expired = feed.entity.add(id="expired-16").alert
    _translation(expired.header_text, "Expired", "en")
    period = expired.active_period.add()
    period.start = header_ts - 600
    period.end = header_ts - 1
    expired.effect = rt.Alert.DETOUR
    expired.informed_entity.add().route_id = "16"

    future = feed.entity.add(id="future-12").alert
    _translation(future.header_text, "Future", "en")
    period = future.active_period.add()
    period.start = header_ts + 1
    period.end = header_ts + 60
    future.effect = rt.Alert.DETOUR
    future.informed_entity.add().route_id = "12"

    deleted = feed.entity.add(id="deleted-21")
    deleted.is_deleted = True
    _translation(deleted.alert.header_text, "Old alert", "en")
    deleted.alert.informed_entity.add().route_id = "21"

    uncurated = feed.entity.add(id="uncurated-999").alert
    _translation(uncurated.header_text, "Elsewhere", "en")
    uncurated.informed_entity.add().route_id = "999"
    uncurated.informed_entity.add().stop_id = "not-curated"

    unknown = feed.entity.add(id="unknown-severity").alert
    unknown.informed_entity.add().route_id = "4"

    both = feed.entity.add(id="both-route-stop").alert
    _translation(both.header_text, "Route 21 at stop 421", "en")
    both.effect = rt.Alert.MODIFIED_SERVICE
    both.severity_level = rt.Alert.WARNING
    selector = both.informed_entity.add()
    selector.route_id = "21"
    both.informed_entity.add().stop_id = "421"

    no_match = feed.entity.add(id="no-informed").alert
    _translation(no_match.header_text, "Citywide", "en")

    feed.entity.add(id="a-vehicle").vehicle.vehicle.id = "v1"
    return feed.SerializeToString()


def _vehicles_pb(ts: int) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = ts
    entity = feed.entity.add(id="v1")
    entity.vehicle.vehicle.id = "v1"
    entity.vehicle.trip.trip_id = "0001"
    entity.vehicle.trip.route_id = "21"
    entity.vehicle.position.latitude = 39.95
    entity.vehicle.position.longitude = -75.16
    entity.vehicle.timestamp = ts - 5
    return feed.SerializeToString()


def _trip_updates_pb(ts: int) -> bytes:
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = ts
    trip_update = feed.entity.add(id="t1").trip_update
    trip_update.trip.trip_id = "0001"
    trip_update.trip.route_id = "21"
    trip_update.timestamp = ts - 5
    stu = trip_update.stop_time_update.add(stop_sequence=1, stop_id="421")
    stu.arrival.time = ts + 60
    return feed.SerializeToString()


def _station_status_json(ts: int) -> bytes:
    station = {
        "station_id": "s1",
        "num_bikes_available": 5,
        "num_docks_available": 10,
        "is_installed": True,
        "is_renting": True,
        "is_returning": True,
        "last_reported": ts - 5,
    }
    return json.dumps({"last_updated": ts, "stations": [station], "data": {"stations": [station]}}).encode()


def _fetchers(
    clock: Any,
    *,
    alerts: FeedFetcher | None = None,
    alert_ts_factory: Any | None = None,
) -> dict[FeedName, FeedFetcher]:
    async def vehicles() -> FeedFetchOutcome:
        t = int(clock())
        return FeedFetchOutcome("vehicles", t - 1, t, 200, True, None, _vehicles_pb(t - 5))

    async def trip_updates() -> FeedFetchOutcome:
        t = int(clock())
        return FeedFetchOutcome("trip_updates", t - 1, t, 200, True, None, _trip_updates_pb(t - 5))

    async def station_status() -> FeedFetchOutcome:
        t = int(clock())
        return FeedFetchOutcome(
            "station_status", t - 1, t, 200, True, None, _station_status_json(t - 4)
        )

    async def service_alerts() -> FeedFetchOutcome:
        if alerts is not None:
            return await alerts()
        t = int(clock())
        if alert_ts_factory is not None:
            payload = _service_alerts_pb(alert_ts_factory())
        else:
            payload = _service_alerts_pb(t - 10)
        return FeedFetchOutcome("service_alerts", t - 1, t, 200, True, None, payload)

    return {
        "vehicles": vehicles,
        "trip_updates": trip_updates,
        "station_status": station_status,
        "service_alerts": service_alerts,
    }


class Clock:
    def __init__(self, t: int) -> None:
        self.t = t

    def __call__(self) -> float:
        return float(self.t)


def _scalar(con: Any, sql: str, params: list[Any] | None = None) -> Any:
    row = con.execute(sql, params or []).fetchone()
    assert row is not None
    return row[0]


# --- decoding -------------------------------------------------------------------------------


def test_decode_service_alerts_filters_maps_and_orders_rows():
    header_ts = 1000
    decoded = decode_service_alerts(_service_alerts_pb(header_ts))
    assert decoded.header_ts == header_ts
    assert decoded.max_entity_ts is None
    assert [
        (row.alert_id, row.corridor_id, row.route_id) for row in decoded.rows
    ] == [
        ("both-route-stop", "market-chestnut", "21"),
        ("broad-4", "broad", "4"),
        ("detour-21-42", "market-chestnut", "21"),
        ("detour-21-42", "market-chestnut", "42"),
        ("stop-421", "market-chestnut", None),
        ("unknown-severity", "broad", "4"),
    ]

    detour = decoded.rows[2]
    assert (
        detour.effect,
        detour.cause,
        detour.severity,
        detour.header_text,
        detour.description_text,
        detour.url,
        detour.active_start,
        detour.active_end,
    ) == (
        "DETOUR",
        "CONSTRUCTION",
        "warning",
        "Route 21/42 detour",
        "Use Market St",
        "https://example.test/detour",
        940,
        1600,
    )
    broad = decoded.rows[1]
    assert (broad.effect, broad.severity, broad.active_start, broad.active_end) == (
        "SIGNIFICANT_DELAYS",
        "info",
        990,
        1120,
    )
    stop = decoded.rows[4]
    assert (stop.effect, stop.cause, stop.severity, stop.active_start, stop.active_end) == (
        "NO_SERVICE",
        "MAINTENANCE",
        "severe",
        None,
        None,
    )
    unknown = decoded.rows[5]
    assert (
        unknown.effect,
        unknown.cause,
        unknown.severity,
        unknown.header_text,
        unknown.description_text,
        unknown.url,
    ) == ("UNKNOWN_EFFECT", None, "warning", "SEPTA service alert", None, None)


def test_decode_service_alerts_empty_valid_and_rejects_empty_bytes():
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = 500
    decoded = decode_service_alerts(feed.SerializeToString())
    assert (decoded.header_ts, decoded.rows) == (500, [])
    with pytest.raises(ValueError):
        decode_service_alerts(b"")


def test_decode_service_alerts_multi_period_open_end_preserves_none():
    header_ts = 1000
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = header_ts
    alert = feed.entity.add(id="multi-period").alert
    _translation(alert.header_text, "Multi-period detour", "en")
    alert.effect = rt.Alert.DETOUR
    alert.severity_level = rt.Alert.WARNING
    alert.informed_entity.add().route_id = "21"
    bounded = alert.active_period.add()
    bounded.start = header_ts - 100
    bounded.end = header_ts + 200
    open_ended = alert.active_period.add()
    open_ended.start = header_ts - 50

    decoded = decode_service_alerts(feed.SerializeToString())
    (row,) = decoded.rows
    assert (row.alert_id, row.corridor_id, row.route_id) == (
        "multi-period",
        "market-chestnut",
        "21",
    )
    assert (row.active_start, row.active_end) == (900, None)


def test_service_alerts_settings_default_and_env(monkeypatch: pytest.MonkeyPatch):
    assert "rtServiceAlerts.pb" in Settings().septa_service_alerts_url
    monkeypatch.setenv("SEPTA_SERVICE_ALERTS_URL", "http://alerts.test/rt.pb")
    assert load_settings().septa_service_alerts_url == "http://alerts.test/rt.pb"


# --- tick persistence and resilience --------------------------------------------------------


@pytest.mark.parametrize(
    ("completed", "header", "expected"),
    [
        (99, None, []),
        (100, None, [(100, 200)]),
        (150, None, [(100, 200)]),
        (200, None, []),
        (300, None, []),
        (400, None, [(400, 500)]),
        (500, None, []),
        (400, 300, []),  # A real header takes precedence over completion.
    ],
)
def test_alert_periods_at_poll_completion(
    completed: int, header: int | None, expected: list[tuple[int, int]]
):
    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    if header is not None:
        feed.header.timestamp = header
    alert = feed.entity.add(id="detour").alert
    alert.informed_entity.add().route_id = "21"
    alert.active_period.add(start=100, end=200)
    alert.active_period.add(start=400, end=500)
    feed.entity.add(id="ongoing").alert.informed_entity.add().route_id = "21"
    clock = Clock(completed + 1)

    async def fetch() -> FeedFetchOutcome:
        return FeedFetchOutcome(
            "service_alerts", completed - 1, completed, 200, True, None, feed.SerializeToString()
        )

    async def outage() -> FeedFetchOutcome:
        return FeedFetchOutcome("service_alerts", 299, 300, 503, False, "http_503", None)

    async def scenario(db: DatabaseWorker) -> None:
        tick = await run_tick(db, fetchers=_fetchers(clock, alerts=fetch), clock=clock)
        poll = tick.polls[-1]
        assert poll.ok and poll.header_ts == header
        if header is None:
            health = alert_feed_health(next_alert_feed(FeedHealthStatus(), tick.polls), clock.t, 300)
            assert health.status == "degraded" and health.age_s is None
        assert poll.entity_count == 1 + len(expected)

        def snapshot(con: Any, t: int) -> list[tuple[int | None, int | None]]:
            live = active_alerts_payload(con, t)
            assert live.as_of == completed
            assert alerts_for_frame(con, t) == live.alerts
            assert any(a.alert_id == "ongoing" for a in live.alerts)
            return [(a.starts_at, a.ends_at) for a in live.alerts if a.alert_id == "detour"]

        assert await db.run(lambda con: snapshot(con, completed)) == expected
        if completed == 150:
            clock.t = 300
            failed = await run_tick(db, fetchers=_fetchers(clock, alerts=outage), clock=clock)
            assert not failed.polls[-1].ok
            assert await db.run(lambda con: snapshot(con, 300)) == []
            assert await db.run(lambda con: snapshot(con, 150)) == expected

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))


def test_run_tick_persists_service_alerts_and_groups_snapshot():
    clock = Clock(1000)

    async def scenario(db: DatabaseWorker) -> None:
        result = await run_tick(
            db,
            fetchers=_fetchers(clock, alert_ts_factory=lambda: 990),
            clock=clock,
            tick_id="tick-alerts-ok",
        )
        assert [poll.feed for poll in result.polls] == [
            "vehicles",
            "trip_updates",
            "station_status",
            "service_alerts",
        ]
        alerts_poll = result.polls[-1]
        assert (alerts_poll.ok, alerts_poll.header_ts, alerts_poll.entity_count) == (
            True,
            990,
            5,
        )

        def inspect(con: Any) -> tuple[list[tuple[Any, ...]], ServiceAlertsPayload]:
            rows = con.execute(
                "SELECT tick_id, poll_id, received_at, alert_id, corridor_id, route_id "
                "FROM service_alerts ORDER BY alert_id, corridor_id, COALESCE(route_id, '')"
            ).fetchall()
            payload = active_alerts_payload(con, as_of=1000)
            return rows, payload

        rows, payload = await db.run(inspect)
        assert rows[0] == (
            "tick-alerts-ok",
            "tick-alerts-ok:service_alerts",
            1000,
            "both-route-stop",
            "market-chestnut",
            "21",
        )
        assert len(rows) == 6
        assert payload.as_of == 1000
        assert [alert.alert_id for alert in payload.alerts] == [
            "stop-421",
            "both-route-stop",
            "detour-21-42",
            "unknown-severity",
            "broad-4",
        ]
        detour = payload.alerts[2]
        assert (detour.corridor_ids, detour.route_ids) == (["market-chestnut"], ["21", "42"])
        assert [(a.alert_id, a.corridor_ids, a.route_ids) for a in payload.alerts] == [
            ("stop-421", ["market-chestnut"], []),
            ("both-route-stop", ["market-chestnut"], ["21"]),
            ("detour-21-42", ["market-chestnut"], ["21", "42"]),
            ("unknown-severity", ["broad"], ["4"]),
            ("broad-4", ["broad"], ["4"]),
        ]
        assert await db.run(lambda con: alerts_for_frame(con, 1000)) == payload.alerts
        assert await db.run(lambda con: alerts_for_frame(con, 999)) == []

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))


@pytest.mark.parametrize(
    ("mode", "expected_code"),
    [
        ("http_503", "http_503"),
        ("raises", "fetch_error"),
        ("timeout", "timeout"),
        ("corrupt", "decode_error"),
    ],
)
def test_service_alert_outage_or_corrupt_payload_never_degrades_core_detection(
    mode: str, expected_code: str
):
    clock = Clock(1000)

    async def scenario(db: DatabaseWorker) -> None:
        first = await run_tick(
            db,
            fetchers=_fetchers(clock, alert_ts_factory=lambda: 990),
            clock=clock,
            tick_id="tick-core-first",
        )
        assert first.polls[-1].ok
        before = await db.run(
            lambda con: {
                table: _scalar(con, f"SELECT count(*) FROM {table}")
                for table in ("vehicle_positions", "trip_updates", "stop_time_updates", "station_status")
            }
        )

        clock.t = 1060

        async def failing_alerts() -> FeedFetchOutcome:
            if mode == "raises":
                raise RuntimeError("service alerts unavailable")
            if mode == "timeout":
                await asyncio.sleep(1)
                raise AssertionError("unreachable")
            if mode == "corrupt":
                return FeedFetchOutcome(
                    "service_alerts", 1059, 1060, 200, True, None, b"\xff\xffnot-protobuf"
                )
            return FeedFetchOutcome("service_alerts", 1059, 1060, 503, False, "http_503", None)

        result = await run_tick(
            db,
            fetchers=_fetchers(clock, alerts=failing_alerts),
            timeout_s=0.05 if mode == "timeout" else 1.0,
            clock=clock,
            tick_id="tick-core-second",
        )
        by_feed = {poll.feed: poll for poll in result.polls}
        assert all(by_feed[feed].ok for feed in ("vehicles", "trip_updates", "station_status"))
        assert by_feed["service_alerts"].ok is False
        assert by_feed["service_alerts"].error_code == expected_code

        after = await db.run(
            lambda con: {
                table: _scalar(con, f"SELECT count(*) FROM {table}")
                for table in ("vehicle_positions", "trip_updates", "stop_time_updates", "station_status")
            }
        )
        assert after == {table: count + 1 for table, count in before.items()}

        frame = await db.run(lambda con: compute_frame(con, 1060, recording_id="live"))
        assert frame.feed_health["vehicles"].status == "healthy"
        assert frame.feed_health["trip_updates"].status == "healthy"
        assert frame.feed_health["station_status"].status == "healthy"
        assert "service_alerts" not in frame.feed_health

        # The last successful alert snapshot survives an outage or corrupt poll.
        payload = await db.run(lambda con: active_alerts_payload(con, as_of=1060))
        assert payload.as_of == 1000
        assert [alert.alert_id for alert in payload.alerts] == [
            "stop-421",
            "both-route-stop",
            "detour-21-42",
            "unknown-severity",
            "broad-4",
        ]

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))


def test_run_tick_http_path_fetches_configured_service_alerts_url():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.url.path == "/vp":
            return httpx.Response(200, content=_vehicles_pb(995))
        if request.url.path == "/tu":
            return httpx.Response(200, content=_trip_updates_pb(995))
        if request.url.path == "/alerts":
            return httpx.Response(200, content=_service_alerts_pb(990))
        return httpx.Response(200, content=_station_status_json(996))

    settings = Settings(
        septa_vehicles_url="http://mock/vp",
        septa_trip_updates_url="http://mock/tu",
        septa_service_alerts_url="http://mock/alerts",
        indego_station_status_url="http://mock/status",
    )

    async def scenario(db: DatabaseWorker) -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await run_tick(
                db,
                settings=settings,
                client=client,
                timeout_s=1.0,
                clock=Clock(1000),
                tick_id="tick-http-alerts",
            )
        by_feed = {poll.feed: poll for poll in result.polls}
        assert by_feed["service_alerts"].ok and by_feed["service_alerts"].header_ts == 990
        payload = await db.run(lambda con: active_alerts_payload(con, as_of=1000))
        assert payload.alerts
        assert all(alert.alert_id for alert in payload.alerts)

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))
    assert sorted(requested) == [
        "http://mock/alerts",
        "http://mock/status",
        "http://mock/tu",
        "http://mock/vp",
    ]


# --- alert active-window filtering and fallback staleness -----------------------------------


def _insert_alert_poll(
    con: Any, poll_id: str, completed_at: int, *, ok: bool
) -> None:
    con.execute(
        "INSERT INTO polls (poll_id, tick_id, feed, started_at, completed_at, ok, entity_count) "
        "VALUES (?, 'tick-fixed', 'service_alerts', ?, ?, ?, 0)",
        [poll_id, completed_at - 1, completed_at, ok],
    )


def _insert_alert_row(
    con: Any,
    poll_id: str,
    alert_id: str,
    *,
    active_start: int | None,
    active_end: int | None,
    received_at: int,
) -> None:
    con.execute(
        "INSERT INTO service_alerts (tick_id, poll_id, received_at, alert_id, corridor_id, "
        "route_id, effect, cause, severity, header_text, description_text, url, active_start, "
        "active_end) VALUES ('tick-fixed', ?, ?, ?, 'broad', '4', 'DETOUR', NULL, 'warning', "
        "?, NULL, NULL, ?, ?)",
        [poll_id, received_at, alert_id, alert_id, active_start, active_end],
    )


@pytest.mark.parametrize("latest_failed", [False, True])
def test_alerts_filters_expired_and_future_windows_at_as_of(latest_failed: bool):
    con = open_connection(threads=1)
    try:
        _insert_alert_poll(con, "p-ok", 1000, ok=True)
        _insert_alert_row(
            con,
            "p-ok",
            "expired",
            active_start=800,
            active_end=1000,
            received_at=1000,
        )
        _insert_alert_row(
            con,
            "p-ok",
            "future",
            active_start=1201,
            active_end=1500,
            received_at=1000,
        )
        _insert_alert_row(
            con,
            "p-ok",
            "active-now",
            active_start=900,
            active_end=1201,
            received_at=1000,
        )
        if latest_failed:
            _insert_alert_poll(con, "p-failed", 1160, ok=False)
            payload = active_alerts_payload(con, as_of=1200)
        else:
            payload = active_alerts_payload(con, as_of=1000)
        assert [alert.alert_id for alert in payload.alerts] == ["active-now"]
        assert payload.as_of == 1000
    finally:
        con.close()


def test_service_alert_fallback_is_empty_past_staleness_cap():
    con = open_connection(threads=1)
    try:
        _insert_alert_poll(con, "p-ok", 1000, ok=True)
        _insert_alert_row(
            con,
            "p-ok",
            "still-active",
            active_start=900,
            active_end=None,
            received_at=1000,
        )
        _insert_alert_poll(con, "p-failed", 1200, ok=False)

        within_cap = active_alerts_payload(con, as_of=1300)
        assert within_cap.as_of == 1000
        assert [alert.alert_id for alert in within_cap.alerts] == ["still-active"]

        stale = active_alerts_payload(con, as_of=1301)
        assert stale == ServiceAlertsPayload()
    finally:
        con.close()


# --- checked-in fixture and replay compatibility --------------------------------------------


@pytest.mark.parametrize("fixture_dir", [RUSH_FIXTURE, OBSERVED_FIXTURE])
def test_checked_in_fixtures_load_without_service_alert_table_file(fixture_dir: Path):
    assert not (fixture_dir / "service_alerts.parquet").exists()
    con = open_connection(threads=1)
    try:
        counts = load_tables_from_parquet(con, fixture_dir)
        assert counts["service_alerts"] == 0
        # A previously present snapshot is cleared when an older fixture has no alert file.
        con.execute(
            "INSERT INTO service_alerts VALUES "
            "('t','p',1,'a','broad',NULL,'DETOUR',NULL,'warning','h',NULL,NULL,NULL,NULL)"
        )
        assert load_tables_from_parquet(con, fixture_dir)["service_alerts"] == 0
        assert alerts_for_frame(con, 9_999_999_999) == []
        con.execute("DROP TABLE service_alerts")
        assert active_alerts_payload(con, 9_999_999_999).alerts == []
    finally:
        con.close()


def test_seeded_replay_export_and_api_attach_fixture_service_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixtures_root = tmp_path / "fixtures"
    fixture_dir = fixtures_root / RUSH_FIXTURE.name
    shutil.copytree(RUSH_FIXTURE, fixture_dir)
    manifest = RecordingManifest.model_validate_json((fixture_dir / "manifest.json").read_text())
    last_as_of = manifest.ticks[-1].tick_closed_at

    con = open_connection(threads=1)
    try:
        load_tables_from_parquet(con, fixture_dir)
        tick_id = _scalar(
            con, "SELECT tick_id FROM ticks WHERE tick_closed_at = ?", [last_as_of]
        )
        con.execute(
            "INSERT INTO polls (poll_id, tick_id, feed, started_at, completed_at, header_ts, "
            "max_entity_ts, http_status, ok, error_code, entity_count) "
            "VALUES ('extra:service_alerts', ?, 'service_alerts', ?, ?, ?, NULL, 200, true, NULL, 1)",
            [tick_id, last_as_of - 1, last_as_of, last_as_of - 2],
        )
        con.execute(
            "INSERT INTO service_alerts VALUES (?, ?, ?, 'alert-1', 'broad', '4', 'DETOUR', "
            "'CONSTRUCTION', 'warning', 'Route 4 detour', 'Use Route 16', "
            "'https://example.test/alerts/1', ?, ?)",
            [tick_id, "extra:service_alerts", last_as_of, last_as_of - 60, last_as_of + 3600],
        )
        export_tables_to_parquet(con, fixture_dir, ("polls", "service_alerts"))
    finally:
        con.close()

    # The server has no startup bundle here, so it replays the edited fixture itself.
    monkeypatch.setattr(replay_export, "STARTUP_BUNDLE_PATH", tmp_path / "missing-startup.json")
    settings = Settings(
        mode="replay",
        fixtures_dir=fixtures_root,
        default_recording_id=RUSH_FIXTURE.name,
    )
    with TestClient(create_app(settings)) as client:
        assert len(client.get("/api/recordings").json()["recordings"]) == 1
        responses = [
            client.get(
                f"/api/replay/{RUSH_FIXTURE.name}/state", params={"asOf": tick.tick_closed_at}
            )
            for tick in manifest.ticks
        ]
        assert all(response.status_code == 200 for response in responses)
        payload = client.get("/api/service-alerts")

    frames = [CorridorFrame.model_validate(response.json()) for response in responses]
    assert all(frame.service_alerts == [] for frame in frames[:-1])
    alert = frames[-1].service_alerts[0]
    assert (
        alert.alert_id,
        alert.corridor_ids,
        alert.route_ids,
        alert.effect,
        alert.cause,
        alert.severity,
        alert.header,
        alert.description,
        alert.url,
        alert.starts_at,
        alert.ends_at,
    ) == (
        "alert-1",
        ["broad"],
        ["4"],
        "DETOUR",
        "CONSTRUCTION",
        "warning",
        "Route 4 detour",
        "Use Route 16",
        "https://example.test/alerts/1",
        last_as_of - 60,
        last_as_of + 3600,
    )

    assert payload.status_code == 200
    assert payload.headers["cache-control"] == "no-store"
    assert ServiceAlertsPayload.model_validate(payload.json()) == ServiceAlertsPayload(
        as_of=last_as_of, alerts=[alert]
    )

    out = tmp_path / "demo"
    replay_export.export_replay_bundle(
        fixtures_root, out, default_recording_id=RUSH_FIXTURE.name
    )
    exported_frame = json.loads(
        (out / RUSH_FIXTURE.name / "frames" / f"{last_as_of}.json").read_text()
    )
    assert exported_frame["service_alerts"] == [
        alert.model_dump(mode="json")
    ]


def test_checked_in_replay_api_serves_empty_alerts_without_failing(
    real_replay_client: TestClient,
):
    manifest = RecordingManifest.model_validate_json((RUSH_FIXTURE / "manifest.json").read_text())
    first_as_of = manifest.first_selectable_as_of
    client = real_replay_client
    payload = client.get("/api/service-alerts")
    assert payload.status_code == 200
    assert ServiceAlertsPayload.model_validate(payload.json()).alerts == []
    frame = client.get(
        f"/api/replay/{RUSH_FIXTURE.name}/state", params={"asOf": first_as_of}
    )
    assert frame.status_code == 200
    assert CorridorFrame.model_validate(frame.json()).service_alerts == []
    other = client.get(
        f"/api/replay/{OBSERVED_FIXTURE.name}/manifest"
    )
    assert other.status_code == 200
    other_tick = other.json()["ticks"][0]["tick_closed_at"]
    other_frame = client.get(
        f"/api/replay/{OBSERVED_FIXTURE.name}/state", params={"asOf": other_tick}
    )
    assert other_frame.status_code == 200
    assert CorridorFrame.model_validate(other_frame.json()).service_alerts == []


# --- live API snapshot ----------------------------------------------------------------------


def test_live_service_alerts_api_updates_after_ticks_and_keeps_last_snapshot(tmp_path: Path):
    fixtures = tmp_path / "empty-fixtures"
    fixtures.mkdir()
    clock = Clock(1000)
    alert_available = True

    async def alerts() -> FeedFetchOutcome:
        if not alert_available:
            return FeedFetchOutcome("service_alerts", 1059, 1060, 503, False, "http_503", None)
        return FeedFetchOutcome("service_alerts", 999, 1000, 200, True, None, _service_alerts_pb(990))

    def fetchers() -> dict[FeedName, FeedFetcher]:
        base = _fetchers(clock, alerts=alerts)
        return base

    async def no_static(db: DatabaseWorker) -> None:
        return None

    app = create_app(
        Settings(mode="live", fixtures_dir=fixtures, default_recording_id=""),
        fetchers=fetchers(),
        static_initializer=no_static,
        start_poller=False,
        clock=clock,
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            runtime = app.state.runtime
            assert runtime.poller is not None
            first = await runtime.poller.poll_once()
            assert first is not None
            response = await client.get("/api/service-alerts")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            payload = ServiceAlertsPayload.model_validate(response.json())
            assert payload.as_of == 1000
            assert [alert.alert_id for alert in payload.alerts] == [
                "stop-421",
                "both-route-stop",
                "detour-21-42",
                "unknown-severity",
                "broad-4",
            ]

            nonlocal alert_available
            alert_available = False
            clock.t = 1060
            second = await runtime.poller.poll_once()
            assert second is not None and second.as_of == 1060
            degraded = ServiceAlertsPayload.model_validate(
                (await client.get("/api/service-alerts")).json()
            )
            assert degraded.as_of == 1000
            assert [alert.alert_id for alert in degraded.alerts] == [
                alert.alert_id for alert in payload.alerts
            ]

    asyncio.run(scenario())
