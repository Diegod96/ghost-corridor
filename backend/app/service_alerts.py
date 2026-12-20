"""Service-alert persistence reads and the live alert snapshot for the API/UI.

Alerts never gate core detections: they are stored per poll like the other feeds, but a
missing table, failed poll or absent fixture simply yields an empty payload.
"""

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import duckdb
import httpx

from app.config import DETECTION_CONFIG, DetectionConfig, Settings
from app.db import DatabaseWorker
from app.poller import FrameRingBuffer, LivePoller
from app.schemas import CorridorFrame, FeedName, ServiceAlert, ServiceAlertsPayload
from app.tick import FeedFetcher

logger = logging.getLogger(__name__)

_SEVERITY_RANK = {"severe": 0, "warning": 1, "info": 2}
# Keep briefly retained snapshots across an alert-feed outage, but not indefinitely.
_MAX_FALLBACK_AGE_S = max(DETECTION_CONFIG.septa_freshness_s, 300)


def _latest_alert_poll(
    con: duckdb.DuckDBPyConnection, as_of: int | None, *, ok_only: bool
) -> tuple[str, int, bool] | None:
    clauses = ["feed = 'service_alerts'"]
    params: list[Any] = []
    if ok_only:
        clauses.append("ok = true")
    if as_of is not None:
        clauses.append("completed_at <= ?")
        params.append(as_of)
    row = con.execute(
        "SELECT poll_id, completed_at, ok FROM polls WHERE "
        + " AND ".join(clauses)
        + " ORDER BY completed_at DESC, poll_id DESC LIMIT 1",
        params,
    ).fetchone()
    return (str(row[0]), int(row[1]), bool(row[2])) if row else None


def active_alerts_payload(
    con: duckdb.DuckDBPyConnection, as_of: int | None = None
) -> ServiceAlertsPayload:
    """Group the latest successful alert snapshot visible at `as_of` into corridor alerts."""
    try:
        latest = _latest_alert_poll(con, as_of, ok_only=False)
        if latest is None:
            return ServiceAlertsPayload()
        fallback = not latest[2]
        ok_poll = latest if not fallback else _latest_alert_poll(con, as_of, ok_only=True)
        if ok_poll is None:
            return ServiceAlertsPayload()
        poll_id, completed_at, _ok = ok_poll
        if (
            as_of is not None
            and fallback
            and as_of - completed_at > _MAX_FALLBACK_AGE_S
        ):
            return ServiceAlertsPayload()
        rows = con.execute(
            "SELECT alert_id, corridor_id, route_id, effect, cause, severity, header_text, "
            "description_text, url, active_start, active_end "
            "FROM service_alerts WHERE poll_id = ? "
            "ORDER BY alert_id, corridor_id, COALESCE(route_id, '')",
            [poll_id],
        ).fetchall()
    except duckdb.Error as exc:
        logger.debug("service alerts unavailable: %s", exc)
        return ServiceAlertsPayload()

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        (
            alert_id,
            corridor_id,
            route_id,
            effect,
            cause,
            severity,
            header_text,
            description_text,
            url,
            active_start,
            active_end,
        ) = row
        if as_of is not None and (
            (active_end is not None and active_end <= as_of)
            or (active_start is not None and active_start > as_of)
        ):
            continue
        entry = grouped.setdefault(
            alert_id,
            {
                "corridor_ids": [],
                "route_ids": [],
                "effect": effect,
                "cause": cause,
                "severity": severity,
                "header": header_text,
                "description": description_text,
                "url": url,
                "starts_at": active_start,
                "ends_at": active_end,
            },
        )
        if corridor_id not in entry["corridor_ids"]:
            entry["corridor_ids"].append(corridor_id)
        if route_id is not None and route_id not in entry["route_ids"]:
            entry["route_ids"].append(route_id)
    alerts = [
        ServiceAlert(
            alert_id=alert_id,
            corridor_ids=entry["corridor_ids"],
            route_ids=sorted(entry["route_ids"]),
            effect=entry["effect"],
            cause=entry["cause"],
            severity=entry["severity"],
            header=entry["header"],
            description=entry["description"],
            url=entry["url"],
            starts_at=entry["starts_at"],
            ends_at=entry["ends_at"],
        )
        for alert_id, entry in grouped.items()
    ]
    alerts.sort(key=lambda alert: (_SEVERITY_RANK.get(alert.severity, 9), alert.alert_id))
    return ServiceAlertsPayload(as_of=completed_at, alerts=alerts)


def alerts_for_frame(con: duckdb.DuckDBPyConnection, as_of: int) -> list[ServiceAlert]:
    """Alert snapshot attached to a replay frame; empty when the fixture has no alerts."""
    return active_alerts_payload(con, as_of).alerts


class ServiceAlertsPoller(LivePoller):
    """LivePoller that refreshes the in-memory alert snapshot after each published tick."""

    def __init__(
        self,
        db: DatabaseWorker,
        settings: Settings,
        ring_buffer: FrameRingBuffer | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        fetchers: Mapping[FeedName, FeedFetcher] | None = None,
        clock: Callable[[], float] = time.time,
        config: DetectionConfig = DETECTION_CONFIG,
        on_schedule_mismatch: Callable[[], None] | None = None,
        on_alerts: Callable[[ServiceAlertsPayload], None] | None = None,
    ) -> None:
        super().__init__(
            db,
            settings,
            ring_buffer,
            client=client,
            fetchers=fetchers,
            clock=clock,
            config=config,
            on_schedule_mismatch=on_schedule_mismatch,
        )
        self._on_alerts = on_alerts

    async def poll_once(self) -> CorridorFrame | None:
        frame = await super().poll_once()
        if frame is not None:
            try:
                payload = await self.db.run(
                    lambda con: self._refresh_alerts(con, frame.as_of)
                )
                if self._on_alerts is not None:
                    self._on_alerts(payload)
            except Exception:
                logger.exception("service alerts snapshot refresh failed")
        return frame

    def _refresh_alerts(
        self, con: duckdb.DuckDBPyConnection, as_of: int
    ) -> ServiceAlertsPayload:
        cutoff = as_of - self.settings.live_history_retention_s
        try:
            con.execute("DELETE FROM service_alerts WHERE received_at < ?", [cutoff])
        except duckdb.Error:
            pass
        return active_alerts_payload(con, as_of)
