"""Live mode: a single-flight poller that ticks, detects, prunes and publishes frames.

Every DuckDB call runs on the DatabaseWorker thread; HTTP handlers only read the ring buffer.
"""

import asyncio
import contextlib
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping

import duckdb
import httpx

from app.config import DETECTION_CONFIG, DetectionConfig, Settings
from app.db import DatabaseWorker
from app.detector import compute_frame
from app.schemas import (
    CorridorFrame,
    FeedHealthStatus,
    FeedName,
    LiveHealth,
    ServiceAlertsPayload,
)
from app.service_alerts import alert_feed_health, next_alert_feed, refresh_live_alerts
from app.tick import FeedFetcher, run_tick

logger = logging.getLogger(__name__)

# Realtime tables pruned by received_at; polls and ticks have their own time columns.
_RECEIVED_AT_TABLES = ("vehicle_positions", "trip_updates", "stop_time_updates", "station_status")
_POLL_FAILURE_THRESHOLD = 2


class FrameRingBuffer:
    """The last `max_size` published frames, keyed by frame_id, oldest evicted first."""

    def __init__(self, max_size: int = 10) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self.max_size = max_size
        self._frames: OrderedDict[str, CorridorFrame] = OrderedDict()

    def push(self, frame: CorridorFrame) -> None:
        if frame.frame_id in self._frames:
            self._frames.move_to_end(frame.frame_id)
        elif len(self._frames) >= self.max_size:
            self._frames.popitem(last=False)
        self._frames[frame.frame_id] = frame

    def get(self, frame_id: str) -> CorridorFrame | None:
        return self._frames.get(frame_id)

    @property
    def latest(self) -> CorridorFrame | None:
        return next(reversed(self._frames.values()), None)

    def frame_ids(self) -> list[str]:
        return list(self._frames)

    def __len__(self) -> int:
        return len(self._frames)


def prune_live_history(con: duckdb.DuckDBPyConnection, *, cutoff_epoch: int) -> int:
    """Delete realtime rows older than cutoff_epoch in one transaction; return rows deleted."""
    statements = [
        *(f"DELETE FROM {t} WHERE received_at < ?" for t in _RECEIVED_AT_TABLES),
        "DELETE FROM polls WHERE completed_at < ?",
        "DELETE FROM ticks WHERE tick_closed_at < ?",
    ]
    deleted = 0
    con.execute("BEGIN")
    try:
        for sql in statements:
            row = con.execute(sql, [cutoff_epoch]).fetchone()
            deleted += int(row[0]) if row else 0
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return deleted


def query_duckdb_memory_mb(con: duckdb.DuckDBPyConnection) -> float | None:
    """DuckDB's own memory accounting in MB. Call on the DB worker thread only."""
    try:
        row = con.execute(
            "SELECT COALESCE(SUM(memory_usage_bytes), 0) FROM duckdb_memory()"
        ).fetchone()
    except duckdb.Error:
        return None
    return round(int(row[0]) / (1024 * 1024), 2) if row else None


class LivePoller:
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
    ) -> None:
        self.db = db
        self.settings = settings
        self.ring_buffer = (
            ring_buffer
            if ring_buffer is not None
            else FrameRingBuffer(settings.live_ring_buffer_size)
        )
        self.client = client
        self.fetchers = fetchers
        self.clock = clock
        self.config = config
        self.on_schedule_mismatch = on_schedule_mismatch
        self.last_duckdb_memory_mb: float | None = None
        self.alerts = ServiceAlertsPayload()
        self._alert_feed = FeedHealthStatus()
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_progress_at = self.clock()
        self._last_attempt_at: int | None = None
        self._last_success_at: int | None = None
        self._consecutive_failures = 0

    async def poll_once(self) -> CorridorFrame | None:
        """Run one tick and publish its frame; returns None if a tick is already running."""
        if self._lock.locked():
            return None
        async with self._lock:
            retention = self.settings.live_history_retention_s
            config = self.config
            self._last_attempt_at = int(self.clock())
            try:
                tick = await run_tick(
                    self.db,
                    settings=self.settings,
                    client=self.client,
                    fetchers=self.fetchers,
                    clock=self.clock,
                )
                # Feed health describes the poll, so it holds even if detection then fails.
                self._alert_feed = next_alert_feed(self._alert_feed, tick.polls)

                def _detect(
                    con: duckdb.DuckDBPyConnection,
                ) -> tuple[CorridorFrame, ServiceAlertsPayload, float | None]:
                    cutoff = tick.tick_closed_at - retention
                    frame = compute_frame(
                        con, tick.tick_closed_at, recording_id="live", config=config
                    )
                    alerts = refresh_live_alerts(con, frame.as_of, cutoff_epoch=cutoff)
                    prune_live_history(con, cutoff_epoch=cutoff)
                    return frame, alerts, query_duckdb_memory_mb(con)

                frame, alerts, mem_mb = await self.db.run(_detect)
                frame = frame.model_copy(update={"service_alerts": alerts.alerts})
                self.alerts = alerts
                self.ring_buffer.push(frame)
            except Exception:
                self._consecutive_failures += 1
                self._last_progress_at = self.clock()
                raise

            self.last_duckdb_memory_mb = mem_mb
            self._last_progress_at = self.clock()
            self._last_success_at = int(self._last_progress_at)
            self._consecutive_failures = 0
            if (
                self.on_schedule_mismatch is not None
                and frame.gate_status.get("static_match") == "schedule_mismatch"
            ):
                self.on_schedule_mismatch()
            return frame

    def alerts_health(self) -> FeedHealthStatus:
        return alert_feed_health(
            self._alert_feed, int(self.clock()), self.config.septa_freshness_s
        )

    def health(self, frame: CorridorFrame | None) -> LiveHealth:
        """Report progress and frame freshness from the event loop without waiting for a tick."""
        now = self.clock()
        # Allow a missed poll plus the next feed fetch budget before declaring a stall.
        stale_after = 2 * self.settings.poll_interval_s + self.settings.feed_timeout_s
        frame_age = max(0, int(now) - frame.as_of) if frame is not None else None
        if self._stop.is_set() or (self._task is not None and self._task.done()):
            poller_status = "stopped"
        elif now - self._last_progress_at >= stale_after:
            poller_status = "stalled"
        elif self._consecutive_failures >= _POLL_FAILURE_THRESHOLD:
            poller_status = "failing"
        elif self._last_success_at is None:
            poller_status = "starting"
        else:
            poller_status = "healthy"

        if frame_age is None:
            frame_status = "waiting"
        elif frame_age >= stale_after:
            frame_status = "stale"
        else:
            frame_status = "fresh"
        return LiveHealth(
            poller_status=poller_status,
            frame_status=frame_status,
            ready=poller_status == "healthy" and frame_status == "fresh",
            frame_as_of=frame.as_of if frame is not None else None,
            frame_age_s=frame_age,
            stale_after_s=stale_after,
            last_attempt_at=self._last_attempt_at,
            last_success_at=self._last_success_at,
            consecutive_failures=self._consecutive_failures,
        )

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._last_progress_at = self.clock()
        self._task = asyncio.create_task(self._loop(), name="live-poller")

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # a bad tick must never kill the poller
                logger.exception("live poll failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self.settings.poll_interval_s)
