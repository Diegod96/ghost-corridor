"""One poll tick: fetch the three feeds concurrently, then decode and commit them atomically.

Commit-only: detection reads the committed tables later and is not called from here.
"""

import asyncio
import dataclasses
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any, NamedTuple
from uuid import uuid4

import duckdb
import httpx

from app.config import Settings, load_settings
from app.corridors import CURATED_STOP_IDS
from app.db import DatabaseWorker
from app.feeds import (
    FeedFetchOutcome,
    decode_indego_station_status,
    decode_service_alerts,
    decode_trip_updates,
    decode_vehicle_positions,
    fetch_feed,
)
from app.schemas import FeedName, PollRecord

FeedFetcher = Callable[[], Awaitable[FeedFetchOutcome]]

FEED_ORDER: tuple[FeedName, ...] = ("vehicles", "trip_updates", "station_status")
SERVICE_ALERTS_FEED: FeedName = "service_alerts"
ALL_FEED_ORDER: tuple[FeedName, ...] = (*FEED_ORDER, SERVICE_ALERTS_FEED)


class TickResult(NamedTuple):
    tick_id: str
    tick_closed_at: int
    polls: tuple[PollRecord, ...]


async def _guarded(
    feed: FeedName, fetcher: FeedFetcher, timeout_s: float, clock: Callable[[], float]
) -> FeedFetchOutcome:
    started_at = int(clock())

    async def _invoke() -> FeedFetchOutcome:
        return await fetcher()

    task = asyncio.create_task(_invoke())
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        raise
    if not done:
        task.cancel()
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        return FeedFetchOutcome(feed, started_at, int(clock()), None, False, "timeout", None)
    try:
        return task.result()
    except Exception:  # noqa: BLE001 - any fetcher failure becomes a failed poll
        return FeedFetchOutcome(feed, started_at, int(clock()), None, False, "fetch_error", None)


def _feed_url(cfg: Settings, feed: FeedName) -> str:
    return {
        "vehicles": cfg.septa_vehicles_url,
        "trip_updates": cfg.septa_trip_updates_url,
        "station_status": cfg.indego_station_status_url,
        "service_alerts": cfg.septa_service_alerts_url,
    }[feed]


def _insert_rows(
    con: duckdb.DuckDBPyConnection,
    table: str,
    poll: PollRecord,
    rows: Sequence[Any],
) -> None:
    if not rows:
        return
    cols = [f.name for f in dataclasses.fields(rows[0])]
    con.executemany(
        f"INSERT INTO {table} (tick_id, poll_id, received_at, {', '.join(cols)}) "
        f"VALUES ({', '.join('?' * (len(cols) + 3))})",
        [
            (poll.tick_id, poll.poll_id, poll.completed_at, *(getattr(r, c) for c in cols))
            for r in rows
        ],
    )


def _decode_and_commit(
    con: duckdb.DuckDBPyConnection,
    tick_id: str,
    tick_closed_at: int,
    outcomes: Sequence[FeedFetchOutcome],
    curated_stop_ids: AbstractSet[str],
) -> tuple[PollRecord, ...]:
    polls: list[PollRecord] = []
    tables: list[tuple[str, PollRecord, Sequence[Any]]] = []
    for o in outcomes:
        poll = PollRecord(
            poll_id=f"{tick_id}:{o.feed}",
            tick_id=tick_id,
            feed=o.feed,
            started_at=o.started_at,
            completed_at=o.completed_at,
            http_status=o.http_status,
            ok=o.ok,
            error_code=o.error_code,
        )
        if o.ok and o.payload is not None:
            try:
                if o.feed == "vehicles":
                    v = decode_vehicle_positions(o.payload)
                    header_ts, max_ts, count = v.header_ts, v.max_entity_ts, len(v.rows)
                    decoded = [("vehicle_positions", v.rows)]
                elif o.feed == "trip_updates":
                    t = decode_trip_updates(o.payload, curated_stop_ids)
                    header_ts, max_ts, count = t.header_ts, t.max_entity_ts, len(t.trip_rows)
                    decoded = [("trip_updates", t.trip_rows), ("stop_time_updates", t.stop_time_rows)]
                elif o.feed == "service_alerts":
                    a = decode_service_alerts(o.payload, completed_at=o.completed_at)
                    header_ts, max_ts = a.header_ts, a.max_entity_ts
                    count = len({row.alert_id for row in a.rows})
                    decoded = [("service_alerts", a.rows)]
                else:
                    s = decode_indego_station_status(o.payload)
                    header_ts, max_ts, count = s.header_ts, s.max_entity_ts, len(s.rows)
                    decoded = [("station_status", s.rows)]
            except Exception:  # noqa: BLE001 - a corrupt payload must not abort the tick
                poll = poll.model_copy(update={"ok": False, "error_code": "decode_error"})
            else:
                poll = poll.model_copy(
                    update={"header_ts": header_ts, "max_entity_ts": max_ts, "entity_count": count}
                )
                tables.extend((table, poll, rows) for table, rows in decoded)
        polls.append(poll)

    con.execute("BEGIN")
    try:
        con.execute("INSERT INTO ticks VALUES (?, ?)", [tick_id, tick_closed_at])
        cols = list(PollRecord.model_fields)
        con.executemany(
            f"INSERT INTO polls ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [tuple(getattr(p, c) for c in cols) for p in polls],
        )
        for table, poll, rows in tables:
            _insert_rows(con, table, poll, rows)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return tuple(polls)


async def run_tick(
    db: DatabaseWorker,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    fetchers: Mapping[FeedName, FeedFetcher] | None = None,
    curated_stop_ids: AbstractSet[str] = CURATED_STOP_IDS,
    timeout_s: float | None = None,
    clock: Callable[[], float] = time.time,
    tick_id: str | None = None,
) -> TickResult:
    cfg = settings or load_settings()
    per_feed_timeout = timeout_s if timeout_s is not None else cfg.feed_timeout_s

    async def _run_all(
        active: Mapping[FeedName, FeedFetcher], order: Sequence[FeedName]
    ) -> list[FeedFetchOutcome]:
        return await asyncio.gather(
            *(_guarded(f, active[f], per_feed_timeout, clock) for f in order)
        )

    if fetchers is not None:
        order: tuple[FeedName, ...] = (
            (*FEED_ORDER, SERVICE_ALERTS_FEED) if SERVICE_ALERTS_FEED in fetchers else FEED_ORDER
        )
        outcomes = await _run_all(fetchers, order)
    else:

        def _http_fetchers(c: httpx.AsyncClient) -> dict[FeedName, FeedFetcher]:
            return {
                f: (
                    lambda f=f: fetch_feed(
                        c, f, _feed_url(cfg, f), timeout_s=per_feed_timeout, clock=clock
                    )
                )
                for f in ALL_FEED_ORDER
            }

        if client is not None:
            outcomes = await _run_all(_http_fetchers(client), ALL_FEED_ORDER)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as own:
                outcomes = await _run_all(_http_fetchers(own), ALL_FEED_ORDER)

    tick_closed_at = int(clock())
    resolved_tick_id = tick_id or f"tick_{tick_closed_at}_{uuid4().hex[:8]}"
    polls = await db.run(
        lambda con: _decode_and_commit(
            con, resolved_tick_id, tick_closed_at, outcomes, curated_stop_ids
        )
    )
    return TickResult(resolved_tick_id, tick_closed_at, polls)
