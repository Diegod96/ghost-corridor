"""SEPTA GTFS-RT and Indego GBFS: one async fetcher and pure decoders.

Decoders take raw bytes and return rows; tick_id, poll_id and received_at are stamped on
insert by the caller, so the row types carry only the feed-derived columns.
"""

import asyncio
import json
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

import httpx
from google.transit import gtfs_realtime_pb2 as rt

from app.corridors import (
    CURATED_ROUTE_IDS,
    CURATED_STOP_IDS,
    corridors_for_route,
    corridors_for_stop,
)
from app.schemas import FeedName


@dataclass(frozen=True, slots=True)
class FeedFetchOutcome:
    feed: FeedName
    started_at: int
    completed_at: int
    http_status: int | None
    ok: bool
    error_code: str | None
    payload: bytes | None


@dataclass(frozen=True, slots=True)
class VehiclePositionRow:
    vehicle_id: str | None
    trip_id: str | None
    route_id: str | None
    direction_id: int | None
    start_date: str | None
    lat: float | None
    lon: float | None
    bearing: float | None
    speed: float | None
    vehicle_ts: int | None
    current_stop_sequence: int | None
    stop_id: str | None
    current_status: str | None


@dataclass(frozen=True, slots=True)
class TripUpdateRow:
    trip_id: str
    route_id: str | None
    direction_id: int | None
    start_date: str | None
    schedule_relationship: str
    vehicle_id: str | None
    trip_ts: int | None
    delay_s: int | None


@dataclass(frozen=True, slots=True)
class StopTimeUpdateRow:
    trip_id: str
    route_id: str | None
    start_date: str | None
    stop_id: str
    stop_sequence: int | None
    arrival_time: int | None
    arrival_delay: int | None
    departure_time: int | None
    departure_delay: int | None
    schedule_relationship: str


@dataclass(frozen=True, slots=True)
class ServiceAlertRow:
    alert_id: str
    corridor_id: str
    route_id: str | None
    effect: str
    cause: str | None
    severity: str
    header_text: str
    description_text: str | None
    url: str | None
    active_start: int | None
    active_end: int | None


@dataclass(frozen=True, slots=True)
class StationStatusRow:
    station_id: str
    num_bikes_available: int
    num_docks_available: int
    classic_bikes_available: int
    ebikes_available: int
    is_installed: bool
    is_renting: bool
    is_returning: bool
    last_reported: int


@dataclass(frozen=True, slots=True)
class StationInfoRow:
    station_id: str
    name: str
    lat: float
    lon: float
    capacity: int


@dataclass(frozen=True, slots=True)
class DecodedVehicles:
    header_ts: int | None
    max_entity_ts: int | None
    rows: list[VehiclePositionRow]


@dataclass(frozen=True, slots=True)
class DecodedTripUpdates:
    header_ts: int | None
    max_entity_ts: int | None
    trip_rows: list[TripUpdateRow]
    stop_time_rows: list[StopTimeUpdateRow]


@dataclass(frozen=True, slots=True)
class DecodedServiceAlerts:
    header_ts: int | None
    max_entity_ts: int | None
    rows: list[ServiceAlertRow]


@dataclass(frozen=True, slots=True)
class DecodedStationStatus:
    header_ts: int | None
    max_entity_ts: int | None
    rows: list[StationStatusRow]


def _parse(raw: bytes) -> Any:
    if not raw:
        raise ValueError("empty GTFS-RT payload")
    feed = rt.FeedMessage()
    feed.ParseFromString(raw)
    if not feed.IsInitialized():
        raise ValueError("incomplete GTFS-RT FeedMessage (missing required header)")
    return feed


def _opt(msg: Any, name: str) -> Any:
    return getattr(msg, name) if msg.HasField(name) else None


def _str(value: str) -> str | None:
    return value or None


def _header_ts(feed: Any) -> int | None:
    return _opt(feed.header, "timestamp")


def _max(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def decode_vehicle_positions(raw: bytes) -> DecodedVehicles:
    feed = _parse(raw)
    rows: list[VehiclePositionRow] = []
    for entity in feed.entity:
        if not entity.HasField("vehicle"):
            continue
        v = entity.vehicle
        has_pos = v.HasField("position")
        status = v.current_status if v.HasField("current_status") else None
        rows.append(
            VehiclePositionRow(
                vehicle_id=_str(v.vehicle.id),
                trip_id=_str(v.trip.trip_id),
                route_id=_str(v.trip.route_id),
                direction_id=_opt(v.trip, "direction_id"),
                start_date=_str(v.trip.start_date),
                lat=v.position.latitude if has_pos else None,
                lon=v.position.longitude if has_pos else None,
                bearing=_opt(v.position, "bearing") if has_pos else None,
                speed=_opt(v.position, "speed") if has_pos else None,
                vehicle_ts=_opt(v, "timestamp"),
                current_stop_sequence=_opt(v, "current_stop_sequence"),
                stop_id=_str(v.stop_id),
                current_status=(
                    None if status is None else rt.VehiclePosition.VehicleStopStatus.Name(status)
                ),
            )
        )
    return DecodedVehicles(_header_ts(feed), _max([r.vehicle_ts for r in rows]), rows)


def decode_trip_updates(raw: bytes, curated_stop_ids: AbstractSet[str]) -> DecodedTripUpdates:
    feed = _parse(raw)
    trip_rows: list[TripUpdateRow] = []
    stop_rows: list[StopTimeUpdateRow] = []
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        tu = entity.trip_update
        trip_id = tu.trip.trip_id
        if not trip_id:
            continue
        route_id = _str(tu.trip.route_id)
        start_date = _str(tu.trip.start_date)
        trip_rows.append(
            TripUpdateRow(
                trip_id=trip_id,
                route_id=route_id,
                direction_id=_opt(tu.trip, "direction_id"),
                start_date=start_date,
                schedule_relationship=rt.TripDescriptor.ScheduleRelationship.Name(
                    tu.trip.schedule_relationship
                ),
                vehicle_id=_str(tu.vehicle.id),
                trip_ts=_opt(tu, "timestamp"),
                delay_s=_opt(tu, "delay"),
            )
        )
        for stu in tu.stop_time_update:
            if stu.stop_id not in curated_stop_ids:
                continue
            stop_rows.append(
                StopTimeUpdateRow(
                    trip_id=trip_id,
                    route_id=route_id,
                    start_date=start_date,
                    stop_id=stu.stop_id,
                    stop_sequence=_opt(stu, "stop_sequence"),
                    arrival_time=_opt(stu.arrival, "time"),
                    arrival_delay=_opt(stu.arrival, "delay"),
                    departure_time=_opt(stu.departure, "time"),
                    departure_delay=_opt(stu.departure, "delay"),
                    schedule_relationship=rt.TripUpdate.StopTimeUpdate.ScheduleRelationship.Name(
                        stu.schedule_relationship
                    ),
                )
            )
    max_ts = _max([r.trip_ts for r in trip_rows])
    return DecodedTripUpdates(_header_ts(feed), max_ts, trip_rows, stop_rows)


_ALERT_SEVERITY = {
    "SEVERE": "severe",
    "WARNING": "warning",
    "INFO": "info",
    "UNKNOWN_SEVERITY": "warning",
}


def _translated_text(translated: Any) -> str | None:
    """English translation if present, else the first non-empty translation."""
    fallback: list[str] = []
    for translation in translated.translation:
        text = translation.text.strip()
        if not text:
            continue
        language = translation.language.lower()
        if language == "" or language.startswith("en"):
            return text
        fallback.append(text)
    return fallback[0] if fallback else None


def _alert_active_period(
    alert: Any, as_of: int | None
) -> tuple[bool, int | None, int | None]:
    """Select only periods containing the snapshot instant. Unscheduled alerts are indefinite."""
    periods = list(alert.active_period)
    if not periods:
        return True, None, None
    if as_of is None:
        return False, None, None
    active: list[tuple[int | None, int | None]] = []
    for period in periods:
        start = _opt(period, "start")
        end = _opt(period, "end")
        if (start is None or start <= as_of) and (end is None or end > as_of):
            active.append((start, end))
    if not active:
        return False, None, None
    starts = [start for start, _ in active if start is not None]
    if any(end is None for _, end in active):
        return True, (min(starts) if starts else None), None
    ends = [end for _, end in active if end is not None]
    return True, (min(starts) if starts else None), (max(ends) if ends else None)


def _informed_entity_matches(alert: Any) -> set[tuple[str, str | None]]:
    """Curated (corridor_id, route_id) associations; stop-only matches use a null route."""
    route_matches: set[tuple[str, str]] = set()
    stop_matches: set[str] = set()
    for selector in alert.informed_entity:
        route_id = _str(selector.route_id)
        if route_id is None and selector.HasField("trip"):
            route_id = _str(selector.trip.route_id)
        if route_id is not None and route_id in CURATED_ROUTE_IDS:
            route_matches.update((corridor_id, route_id) for corridor_id in corridors_for_route(route_id))
        stop_id = _str(selector.stop_id)
        if stop_id is not None and stop_id in CURATED_STOP_IDS:
            stop_matches.update(corridors_for_stop(stop_id))
    route_corridors = {corridor_id for corridor_id, _ in route_matches}
    matches: set[tuple[str, str | None]] = set(route_matches)
    matches.update((corridor_id, None) for corridor_id in stop_matches if corridor_id not in route_corridors)
    return matches


def decode_service_alerts(raw: bytes, *, completed_at: int | None = None) -> DecodedServiceAlerts:
    """Filter active alerts to curated Philadelphia corridors and route/stop matches."""
    feed = _parse(raw)
    header_ts = _header_ts(feed)
    as_of = header_ts if header_ts is not None else completed_at
    rows: list[ServiceAlertRow] = []
    for index, entity in enumerate(feed.entity):
        if entity.is_deleted or not entity.HasField("alert"):
            continue
        alert = entity.alert
        active, active_start, active_end = _alert_active_period(alert, as_of)
        if not active:
            continue
        matches = _informed_entity_matches(alert)
        if not matches:
            continue
        alert_id = _str(entity.id) or f"alert-{index}"
        header_text = (
            _translated_text(alert.header_text) if alert.HasField("header_text") else None
        ) or "SEPTA service alert"
        description_text = (
            _translated_text(alert.description_text)
            if alert.HasField("description_text")
            else None
        )
        url = _translated_text(alert.url) if alert.HasField("url") else None
        effect = rt.Alert.Effect.Name(alert.effect) if alert.HasField("effect") else "UNKNOWN_EFFECT"
        cause = rt.Alert.Cause.Name(alert.cause) if alert.HasField("cause") else None
        raw_severity = (
            rt.Alert.SeverityLevel.Name(alert.severity_level)
            if alert.HasField("severity_level")
            else "UNKNOWN_SEVERITY"
        )
        severity = _ALERT_SEVERITY.get(raw_severity, "warning")
        for corridor_id, route_id in sorted(matches, key=lambda m: (m[0], m[1] or "")):
            rows.append(
                ServiceAlertRow(
                    alert_id=alert_id,
                    corridor_id=corridor_id,
                    route_id=route_id,
                    effect=effect,
                    cause=cause,
                    severity=severity,
                    header_text=header_text,
                    description_text=description_text,
                    url=url,
                    active_start=active_start,
                    active_end=active_end,
                )
            )
    rows.sort(key=lambda r: (r.alert_id, r.corridor_id, r.route_id or ""))
    return DecodedServiceAlerts(header_ts, None, rows)


def _bike_split(s: dict[str, Any]) -> tuple[int, int]:
    """(classic, ebikes) from GBFS v2.1 types, falling back to (num_bikes_available, 0)."""
    types = s.get("num_bikes_available_types")
    if isinstance(types, dict):
        classic = int(types.get("classic", 0)) + int(types.get("smart", 0))
        return classic, int(types.get("electric", 0))
    vehicle_types = s.get("vehicle_types_available")
    if isinstance(vehicle_types, list):
        classic = ebikes = 0
        for vt in vehicle_types:
            vt_id = str(vt.get("vehicle_type_id", "")).lower()
            count = int(vt.get("count", 0))
            if "electric" in vt_id or "ebike" in vt_id:
                ebikes += count
            elif "classic" in vt_id or "standard" in vt_id or "smart" in vt_id:
                classic += count
        return classic, ebikes
    return int(s.get("num_bikes_available", 0)), 0


def _gbfs_stations(raw: bytes) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError("GBFS payload must be a JSON object")
    body = data.get("data")
    if not isinstance(body, dict) or not isinstance(body.get("stations"), list):
        raise TypeError("GBFS payload missing data.stations array")
    return data, body["stations"]


def decode_indego_station_status(raw: bytes) -> DecodedStationStatus:
    data, stations = _gbfs_stations(raw)
    rows: list[StationStatusRow] = []
    for s in stations:
        classic, ebikes = _bike_split(s)
        rows.append(
            StationStatusRow(
                station_id=str(s["station_id"]),
                num_bikes_available=int(s.get("num_bikes_available", 0)),
                num_docks_available=int(s.get("num_docks_available", 0)),
                classic_bikes_available=classic,
                ebikes_available=ebikes,
                is_installed=bool(s.get("is_installed", 0)),
                is_renting=bool(s.get("is_renting", 0)),
                is_returning=bool(s.get("is_returning", 0)),
                last_reported=int(s.get("last_reported", 0)),
            )
        )
    last_updated = data.get("last_updated")
    header_ts = int(last_updated) if isinstance(last_updated, int | float) else None
    max_ts = max((r.last_reported for r in rows), default=None)
    return DecodedStationStatus(header_ts, max_ts, rows)


def decode_indego_station_info(raw: bytes) -> list[StationInfoRow]:
    _, stations = _gbfs_stations(raw)
    return [
        StationInfoRow(
            station_id=str(s["station_id"]),
            name=str(s["name"]),
            lat=float(s["lat"]),
            lon=float(s["lon"]),
            capacity=int(s.get("capacity", 0)),
        )
        for s in stations
    ]


def trim_gtfs_rt_pb(
    raw: bytes, route_ids: AbstractSet[str], trip_ids: AbstractSet[str] | None = None
) -> bytes:
    """Keep the header and only vehicle/trip_update entities on the given routes or trips."""
    feed = _parse(raw)
    out = rt.FeedMessage()
    out.header.CopyFrom(feed.header)
    for entity in feed.entity:
        if entity.HasField("vehicle"):
            trip = entity.vehicle.trip
        elif entity.HasField("trip_update"):
            trip = entity.trip_update.trip
        else:
            continue
        if trip.route_id in route_ids or (trip_ids is not None and trip.trip_id in trip_ids):
            out.entity.add().CopyFrom(entity)
    return out.SerializeToString()


async def fetch_feed(
    client: httpx.AsyncClient,
    feed: FeedName,
    url: str,
    *,
    timeout_s: float = 10.0,
    clock: Callable[[], float] = time.time,
) -> FeedFetchOutcome:
    started_at = int(clock())
    try:
        resp = await asyncio.wait_for(client.get(url, timeout=timeout_s), timeout=timeout_s)
    except (TimeoutError, httpx.TimeoutException):
        return FeedFetchOutcome(feed, started_at, int(clock()), None, False, "timeout", None)
    except httpx.HTTPError:
        return FeedFetchOutcome(feed, started_at, int(clock()), None, False, "network_error", None)
    completed_at = int(clock())
    if resp.is_success:
        return FeedFetchOutcome(
            feed, started_at, completed_at, resp.status_code, True, None, resp.content
        )
    return FeedFetchOutcome(
        feed, started_at, completed_at, resp.status_code, False, f"http_{resp.status_code}", None
    )
