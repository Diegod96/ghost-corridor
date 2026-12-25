"""Service-alert persistence reads and the live alert snapshot for the API/UI.

Alerts never gate core detections: they are stored per poll like the other feeds, but a
missing table, failed poll or absent fixture simply yields an empty payload.
"""

import logging
from collections.abc import Sequence
from typing import Any

import duckdb

from app.config import DETECTION_CONFIG
from app.poller import LivePoller
from app.schemas import (
    CorridorFrame,
    FeedHealthStatus,
    PollRecord,
    ServiceAlert,
    ServiceAlertsPayload,
)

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
    """LivePoller that attaches active alerts to each frame and tracks the alert feed's health.

    Both attributes are replaced whole on the DB thread and only read by HTTP handlers.
    """

    alerts = ServiceAlertsPayload()
    _feed = FeedHealthStatus()

    def _enrich_frame(
        self, con: duckdb.DuckDBPyConnection, frame: CorridorFrame, polls: Sequence[PollRecord]
    ) -> CorridorFrame:
        try:
            poll = next((p for p in polls if p.feed == "service_alerts"), None)
            if poll is not None:
                self._feed = FeedHealthStatus(
                    ok=poll.ok,
                    last_completed_at=poll.completed_at,
                    # A failed poll has no header, so keep the age of the last good one.
                    last_header_ts=poll.header_ts if poll.ok else self._feed.last_header_ts,
                    error_code=poll.error_code,
                )
            self.alerts = self._refresh_alerts(con, frame.as_of)
            return frame.model_copy(update={"service_alerts": self.alerts.alerts})
        except Exception:
            logger.exception("service alerts snapshot refresh failed")
            return frame

    def alerts_health(self) -> FeedHealthStatus:
        """Alert feed status with its age at request time. Informational: it gates nothing."""
        feed = self._feed
        if feed.last_completed_at is None:
            return feed
        header_ts = feed.last_header_ts
        age = max(0, int(self.clock()) - header_ts) if header_ts is not None else None
        healthy = feed.ok and age is not None and age <= self.config.septa_freshness_s
        return feed.model_copy(
            update={
                "status": "healthy" if healthy else "degraded",
                "age_s": age,
                "error_code": feed.error_code or (None if healthy else "stale"),
            }
        )

    def _refresh_alerts(
        self, con: duckdb.DuckDBPyConnection, as_of: int
    ) -> ServiceAlertsPayload:
        cutoff = as_of - self.settings.live_history_retention_s
        try:
            con.execute("DELETE FROM service_alerts WHERE received_at < ?", [cutoff])
        except duckdb.Error:
            pass
        return active_alerts_payload(con, as_of)
