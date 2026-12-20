"""In-memory DuckDB schema, a single-thread connection owner, and Parquet round-trips.

All timestamps are epoch-second BIGINTs; there is no TIMESTAMPTZ anywhere.
"""

import asyncio
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Self

import duckdb

SCHEMA_TABLES: tuple[str, ...] = (
    "ticks",
    "polls",
    "vehicle_positions",
    "trip_updates",
    "stop_time_updates",
    "station_status",
    "station_information",
    "routes",
    "stops",
    "calendar",
    "calendar_dates",
    "trip_spans",
    "curated_stop_times",
    "stop_station_adjacency",
    "service_alerts",
)

TABLE_ORDER_BY: dict[str, str] = {
    "ticks": "tick_closed_at, tick_id",
    "polls": "tick_id, feed, poll_id",
    "vehicle_positions": (
        "tick_id, poll_id, received_at, vehicle_id, trip_id, route_id, direction_id, "
        "start_date, vehicle_ts, lat, lon, bearing, speed, current_stop_sequence, "
        "stop_id, current_status"
    ),
    "trip_updates": (
        "tick_id, poll_id, received_at, trip_id, start_date, route_id, direction_id, "
        "schedule_relationship, vehicle_id, trip_ts, delay_s"
    ),
    "stop_time_updates": (
        "tick_id, poll_id, received_at, trip_id, start_date, route_id, stop_sequence, stop_id, "
        "arrival_time, arrival_delay, departure_time, departure_delay, schedule_relationship"
    ),
    "station_status": (
        "tick_id, poll_id, received_at, station_id, last_reported, num_bikes_available, "
        "num_docks_available, classic_bikes_available, ebikes_available, is_installed, "
        "is_renting, is_returning"
    ),
    "station_information": "station_id",
    "routes": "route_id",
    "stops": "stop_id",
    "calendar": "service_id",
    "calendar_dates": "service_id, date, exception_type",
    "trip_spans": "trip_id",
    "curated_stop_times": (
        "corridor_id, trip_id, route_id, direction_id, stop_sequence, stop_id, "
        "arrival_sec, departure_sec"
    ),
    "stop_station_adjacency": "corridor_id, stop_id, station_id, distance_m",
    "service_alerts": (
        "alert_id, corridor_id, COALESCE(route_id, ''), tick_id, poll_id, received_at, "
        "effect, cause, severity, header_text, description_text, url, active_start, active_end"
    ),
}

# Fixture bundles recorded before service alerts existed load with this table empty.
OPTIONAL_TABLES: tuple[str, ...] = ("service_alerts",)

# Group repeated observations by entity so Parquet can encode the time series together.
COMPACT_ENTITY_ORDER = {
    "vehicle_positions": "vehicle_id",
    "trip_updates": "trip_id",
    "station_status": "station_id",
}

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS ticks (
    tick_id VARCHAR PRIMARY KEY,
    tick_closed_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS polls (
    poll_id VARCHAR PRIMARY KEY,
    tick_id VARCHAR NOT NULL,
    feed VARCHAR NOT NULL,
    started_at BIGINT NOT NULL,
    completed_at BIGINT NOT NULL,
    header_ts BIGINT,
    max_entity_ts BIGINT,
    http_status INTEGER,
    ok BOOLEAN NOT NULL,
    error_code VARCHAR,
    entity_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS vehicle_positions (
    tick_id VARCHAR NOT NULL,
    poll_id VARCHAR NOT NULL,
    received_at BIGINT NOT NULL,
    vehicle_id VARCHAR,
    trip_id VARCHAR,
    route_id VARCHAR,
    direction_id INTEGER,
    start_date VARCHAR,
    lat DOUBLE,
    lon DOUBLE,
    bearing DOUBLE,
    speed DOUBLE,
    vehicle_ts BIGINT,
    current_stop_sequence INTEGER,
    stop_id VARCHAR,
    current_status VARCHAR
);
CREATE TABLE IF NOT EXISTS trip_updates (
    tick_id VARCHAR NOT NULL,
    poll_id VARCHAR NOT NULL,
    received_at BIGINT NOT NULL,
    trip_id VARCHAR NOT NULL,
    route_id VARCHAR,
    direction_id INTEGER,
    start_date VARCHAR,
    schedule_relationship VARCHAR NOT NULL,
    vehicle_id VARCHAR,
    trip_ts BIGINT,
    delay_s INTEGER
);
CREATE TABLE IF NOT EXISTS stop_time_updates (
    tick_id VARCHAR NOT NULL,
    poll_id VARCHAR NOT NULL,
    received_at BIGINT NOT NULL,
    trip_id VARCHAR NOT NULL,
    route_id VARCHAR,
    start_date VARCHAR,
    stop_id VARCHAR NOT NULL,
    stop_sequence INTEGER,
    arrival_time BIGINT,
    arrival_delay INTEGER,
    departure_time BIGINT,
    departure_delay INTEGER,
    schedule_relationship VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS station_status (
    tick_id VARCHAR NOT NULL,
    poll_id VARCHAR NOT NULL,
    received_at BIGINT NOT NULL,
    station_id VARCHAR NOT NULL,
    num_bikes_available INTEGER NOT NULL,
    num_docks_available INTEGER NOT NULL,
    classic_bikes_available INTEGER NOT NULL,
    ebikes_available INTEGER NOT NULL,
    is_installed BOOLEAN NOT NULL,
    is_renting BOOLEAN NOT NULL,
    is_returning BOOLEAN NOT NULL,
    last_reported BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS station_information (
    station_id VARCHAR PRIMARY KEY,
    name VARCHAR NOT NULL,
    lat DOUBLE NOT NULL,
    lon DOUBLE NOT NULL,
    capacity INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS routes (
    route_id VARCHAR PRIMARY KEY,
    route_short_name VARCHAR,
    route_long_name VARCHAR,
    route_type INTEGER
);
CREATE TABLE IF NOT EXISTS stops (
    stop_id VARCHAR PRIMARY KEY,
    stop_name VARCHAR NOT NULL,
    stop_lat DOUBLE NOT NULL,
    stop_lon DOUBLE NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar (
    service_id VARCHAR PRIMARY KEY,
    monday INTEGER NOT NULL,
    tuesday INTEGER NOT NULL,
    wednesday INTEGER NOT NULL,
    thursday INTEGER NOT NULL,
    friday INTEGER NOT NULL,
    saturday INTEGER NOT NULL,
    sunday INTEGER NOT NULL,
    start_date VARCHAR NOT NULL,
    end_date VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar_dates (
    service_id VARCHAR NOT NULL,
    date VARCHAR NOT NULL,
    exception_type INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trip_spans (
    trip_id VARCHAR PRIMARY KEY,
    service_id VARCHAR NOT NULL,
    route_id VARCHAR NOT NULL,
    direction_id INTEGER,
    block_id VARCHAR,
    start_sec INTEGER NOT NULL,
    end_sec INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS curated_stop_times (
    corridor_id VARCHAR NOT NULL,
    trip_id VARCHAR NOT NULL,
    route_id VARCHAR NOT NULL,
    direction_id INTEGER,
    stop_id VARCHAR NOT NULL,
    stop_sequence INTEGER NOT NULL,
    arrival_sec INTEGER NOT NULL,
    departure_sec INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stop_station_adjacency (
    corridor_id VARCHAR NOT NULL,
    stop_id VARCHAR NOT NULL,
    station_id VARCHAR NOT NULL,
    distance_m DOUBLE NOT NULL
);
CREATE TABLE IF NOT EXISTS service_alerts (
    tick_id VARCHAR NOT NULL,
    poll_id VARCHAR NOT NULL,
    received_at BIGINT NOT NULL,
    alert_id VARCHAR NOT NULL,
    corridor_id VARCHAR NOT NULL,
    route_id VARCHAR,
    effect VARCHAR NOT NULL,
    cause VARCHAR,
    severity VARCHAR NOT NULL,
    header_text VARCHAR NOT NULL,
    description_text VARCHAR,
    url VARCHAR,
    active_start BIGINT,
    active_end BIGINT
);
"""


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(SCHEMA_DDL)


def open_connection(
    *, threads: int = 1, memory_limit: str = "384MB", async_threads: int = 2
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
            "memory_limit": memory_limit,
            "threads": str(threads),
            "async_threads": str(async_threads),
        },
    )
    init_schema(con)
    return con


class DatabaseWorker:
    """Owns one DuckDB connection, created and only ever touched on a single worker thread."""

    def __init__(
        self, *, threads: int = 1, memory_limit: str = "384MB", async_threads: int = 2
    ) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="duckdb-worker")
        self._con: duckdb.DuckDBPyConnection | None = self._executor.submit(
            open_connection,
            threads=threads,
            memory_limit=memory_limit,
            async_threads=async_threads,
        ).result()

    def _call[T](self, fn: Callable[[duckdb.DuckDBPyConnection], T]) -> T:
        if self._con is None:
            raise RuntimeError("DatabaseWorker is closed")
        return fn(self._con)

    async def run[T](self, fn: Callable[[duckdb.DuckDBPyConnection], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._executor, self._call, fn)

    def run_sync[T](self, fn: Callable[[duckdb.DuckDBPyConnection], T]) -> T:
        return self._executor.submit(self._call, fn).result()

    def close(self) -> None:
        if self._con is None:
            return
        con, self._con = self._con, None
        self._executor.submit(con.close).result()
        self._executor.shutdown(wait=True)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.close()


def export_tables_to_parquet(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path,
    tables: Sequence[str] = SCHEMA_TABLES,
    *,
    compact: bool = False,
) -> dict[str, Path]:
    """Write each table to <out_dir>/<table>.parquet (ZSTD) in a fixed row order."""
    out_dir.mkdir(parents=True, exist_ok=True)
    encoding = ", COMPRESSION_LEVEL 17, PARQUET_VERSION V2" if compact else ""
    paths: dict[str, Path] = {}
    for table in tables:
        path = out_dir / f"{table}.parquet"
        order = TABLE_ORDER_BY[table]
        entity_key = COMPACT_ENTITY_ORDER.get(table) if compact else None
        if entity_key is not None:
            order = f"{entity_key}, {order}"
        con.execute(
            f"COPY (SELECT * FROM {table} ORDER BY {order}) "
            f"TO ? (FORMAT parquet, COMPRESSION zstd{encoding})",
            [str(path)],
        )
        paths[table] = path
    return paths


def load_tables_from_parquet(
    con: duckdb.DuckDBPyConnection,
    in_dir: Path,
    tables: Sequence[str] = SCHEMA_TABLES,
    *,
    optional_tables: Sequence[str] = OPTIONAL_TABLES,
) -> dict[str, int]:
    """Atomically replace each requested table from <in_dir>/<table>.parquet; return row counts.

    Optional tables whose Parquet file is absent become empty, keeping older fixtures loadable.
    """
    requested = list(tables)
    optional = set(optional_tables)
    files: dict[str, Path] = {}
    for table in requested:
        TABLE_ORDER_BY[table]  # reject names outside the schema before interpolating
        path = in_dir / f"{table}.parquet"
        if path.is_file():
            files[table] = path
        elif table not in optional:
            raise FileNotFoundError(f"missing required parquet file: {path}")

    counts: dict[str, int] = {}
    con.execute("BEGIN")
    try:
        for table in requested:
            con.execute(f"DELETE FROM {table}")
            path = files.get(table)
            if path is not None:
                con.execute(
                    f"INSERT INTO {table} BY NAME SELECT * FROM read_parquet(?)", [str(path)]
                )
            row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
            counts[table] = row[0] if row else 0
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return counts
