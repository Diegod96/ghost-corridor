"""Prepare live static data away from the live DB, then install it as one snapshot."""

import asyncio
import contextlib
import logging
import zipfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import httpx

from app.config import Settings
from app.db import (
    DatabaseWorker,
    export_tables_to_parquet,
    load_tables_from_parquet,
    open_connection,
)
from app.feeds import StationInfoRow, decode_indego_station_info
from app.gtfs_etl import STATIC_TABLES, build_static_payload, load_static_gtfs
from app.poller import query_duckdb_memory_mb
from app.schemas import StaticPayload

logger = logging.getLogger(__name__)

STATIC_FETCH_TIMEOUT_S = 30.0
STATIC_REFRESH_INTERVAL_S = 6 * 3600
STATIC_MISMATCH_COOLDOWN_S = 15 * 60
STATIC_RETRY_INITIAL_S = 60
STATIC_RETRY_MAX_S = 15 * 60


@dataclass(frozen=True)
class StaticSnapshot:
    body: bytes
    etag: str

    @classmethod
    def from_payload(cls, payload: StaticPayload) -> "StaticSnapshot":
        body = payload.model_dump_json().encode()
        return cls(body, f'"{sha256(body).hexdigest()}"')


async def _fetch(client: httpx.AsyncClient, url: str) -> bytes:
    async with asyncio.timeout(STATIC_FETCH_TIMEOUT_S):
        response = await client.get(url, timeout=STATIC_FETCH_TIMEOUT_S)
        response.raise_for_status()
        return response.content


def _prepare_static(
    directory: Path, gtfs: bytes, stations: Sequence[StationInfoRow], settings: Settings
) -> StaticSnapshot:
    # A temporary, isolated connection handles ZIP/CSV ETL so live ticks can continue.
    with contextlib.closing(
        open_connection(memory_limit=settings.duckdb_memory_limit, async_threads=1)
    ) as con:
        con.execute("SET temp_directory = ?", [str(directory / "spill")])
        counts = load_static_gtfs(con, gtfs, stations)
        if not (
            counts["routes"]
            and counts["trip_spans"]
            and counts["curated_stop_times"]
            and (counts["calendar"] or counts["calendar_dates"])
        ):
            raise ValueError("GTFS has no usable Philadelphia corridor schedule")
        payload = build_static_payload(con)
        if not payload.stops or any(
            not (-90 <= stop.lat <= 90 and -180 <= stop.lon <= 180) for stop in payload.stops
        ):
            raise ValueError("GTFS has missing or invalid corridor stop coordinates")
        snapshot = StaticSnapshot.from_payload(payload)
        export_tables_to_parquet(con, directory, STATIC_TABLES)
        return snapshot


def _install_static(con: duckdb.DuckDBPyConnection, directory: Path) -> float | None:
    load_tables_from_parquet(con, directory, STATIC_TABLES)
    return query_duckdb_memory_mb(con)


async def _drain_on_cancel[T](operation: Awaitable[T]) -> T:
    # A thread already doing ETL or installing must finish before its temp files are removed.
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await task
        raise


async def default_static_initializer(
    db: DatabaseWorker, settings: Settings, client: httpx.AsyncClient
) -> tuple[StaticSnapshot, float | None]:
    """Fetch and validate both feeds before replacing any live static tables."""
    stations = decode_indego_station_info(await _fetch(client, settings.indego_station_info_url))
    if not stations or any(
        not station.station_id
        or not station.name
        or station.capacity < 0
        or not (-90 <= station.lat <= 90 and -180 <= station.lon <= 180)
        for station in stations
    ):
        raise ValueError("Indego station information is empty or invalid")

    urls = dict.fromkeys((settings.septa_static_gtfs_url, settings.septa_static_gtfs_fallback_url))
    last_error: Exception | None = None
    for url in urls:
        with TemporaryDirectory(prefix="ghost-corridor-static-") as scratch:
            directory = Path(scratch)
            try:
                gtfs = await _fetch(client, url)
                snapshot = await _drain_on_cancel(
                    asyncio.to_thread(_prepare_static, directory, gtfs, stations, settings)
                )
            except (httpx.HTTPError, ValueError, zipfile.BadZipFile, duckdb.Error, OSError) as exc:
                logger.warning("SEPTA static source failed (%s): %s", url, exc)
                last_error = exc
                continue
            memory = await _drain_on_cancel(db.run(partial(_install_static, directory=directory)))
            return snapshot, memory
    raise RuntimeError("all SEPTA static sources failed") from last_error


async def run_static_refresh(
    refresh: Callable[[], Awaitable[None]], mismatch: asyncio.Event
) -> None:
    """Refresh on boot and at intervals, with coalesced mismatch requests and capped backoff."""
    retry_s = STATIC_RETRY_INITIAL_S
    while True:
        try:
            await refresh()
        except Exception:
            logger.exception("live static refresh failed; retrying in %ss", retry_s)
            await asyncio.sleep(retry_s)
            retry_s = min(retry_s * 2, STATIC_RETRY_MAX_S)
            continue

        mismatch.clear()
        retry_s = STATIC_RETRY_INITIAL_S
        loop = asyncio.get_running_loop()
        earliest_mismatch = loop.time() + STATIC_MISMATCH_COOLDOWN_S
        try:
            async with asyncio.timeout(STATIC_REFRESH_INTERVAL_S):
                await mismatch.wait()
                await asyncio.sleep(max(0, earliest_mismatch - loop.time()))
        except TimeoutError:
            pass
