"""SEPTA static GTFS -> DuckDB, plus the canonical StaticPayload built from it.

All GTFS columns are read as VARCHAR so ids keep their leading zeros.
"""

import io
import math
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

import duckdb

from app.config import DETECTION_CONFIG
from app.corridors import CURATED_CORRIDORS
from app.feeds import StationInfoRow
from app.schemas import (
    CuratedCorridorDef,
    StaticCorridorGeometry,
    StaticPayload,
    StaticStation,
    StaticStop,
)

EARTH_RADIUS_M = 6_371_008.8
GTFS_REQUIRED_FILES = (
    "routes.txt",
    "trips.txt",
    "stops.txt",
    "calendar.txt",
    "calendar_dates.txt",
    "stop_times.txt",
)
PHILADELPHIA_BBOX = (-75.2803, 39.8670, -74.9558, 40.1380)

_STATIC_TABLES = (
    "routes",
    "stops",
    "calendar",
    "calendar_dates",
    "trip_spans",
    "curated_stop_times",
    "station_information",
    "stop_station_adjacency",
)


def parse_gtfs_time_to_sec(value: str) -> int:
    h, m, s = value.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def extract_google_bus_zip(source: Path | bytes, dest_dir: Path) -> Path:
    """Write the known GTFS files to dest_dir, unwrapping SEPTA's nested google_bus.zip."""
    with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as outer:
        if "google_bus.zip" in outer.namelist():
            inner = zipfile.ZipFile(io.BytesIO(outer.read("google_bus.zip")))
        else:
            inner = outer
        with inner:
            names = set(inner.namelist())
            for name in GTFS_REQUIRED_FILES:
                if name in names:
                    (dest_dir / name).write_bytes(inner.read(name))
    return dest_dir


def _sec(col: str) -> str:
    """SQL: HH:MM:SS (hours may be >= 24) to seconds, NULL when blank."""
    return (
        f"CASE WHEN coalesce(trim({col}), '') = '' THEN NULL ELSE "
        f"CAST(split_part(trim({col}), ':', 1) AS INTEGER) * 3600 + "
        f"CAST(split_part(trim({col}), ':', 2) AS INTEGER) * 60 + "
        f"CAST(split_part(trim({col}), ':', 3) AS INTEGER) END"
    )


_CSV = "read_csv(?, header = true, all_varchar = true)"


def _load_gtfs_tables(
    con: duckdb.DuckDBPyConnection,
    gtfs_dir: Path,
    station_info: Sequence[StationInfoRow],
    corridors: Sequence[CuratedCorridorDef],
    adjacency_radius_m: float,
) -> None:
    for table in _STATIC_TABLES:
        con.execute(f"DELETE FROM {table}")

    con.execute(
        "INSERT INTO routes SELECT route_id, route_short_name, route_long_name, "
        f"TRY_CAST(route_type AS INTEGER) FROM {_CSV}",
        [str(gtfs_dir / "routes.txt")],
    )
    con.execute(
        "INSERT INTO stops SELECT stop_id, coalesce(stop_name, ''), "
        "CAST(stop_lat AS DOUBLE), CAST(stop_lon AS DOUBLE) "
        f"FROM {_CSV} "
        "WHERE coalesce(trim(stop_lat), '') <> '' AND coalesce(trim(stop_lon), '') <> ''",
        [str(gtfs_dir / "stops.txt")],
    )
    if (gtfs_dir / "calendar.txt").exists():
        days = ", ".join(
            f"CAST({d} AS INTEGER)"
            for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        )
        con.execute(
            f"INSERT INTO calendar SELECT service_id, {days}, start_date, end_date FROM {_CSV}",
            [str(gtfs_dir / "calendar.txt")],
        )
    if (gtfs_dir / "calendar_dates.txt").exists():
        con.execute(
            "INSERT INTO calendar_dates SELECT service_id, date, CAST(exception_type AS INTEGER) "
            f"FROM {_CSV}",
            [str(gtfs_dir / "calendar_dates.txt")],
        )

    con.execute(
        "CREATE OR REPLACE TEMP TABLE _trips AS SELECT trip_id, service_id, route_id, "
        "TRY_CAST(NULLIF(trim(direction_id), '') AS INTEGER) AS direction_id, "
        "NULLIF(trim(block_id), '') AS block_id "
        f"FROM {_CSV}",
        [str(gtfs_dir / "trips.txt")],
    )
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _stop_times AS SELECT trip_id, stop_id, "
        "CAST(stop_sequence AS INTEGER) AS stop_sequence, "
        f"{_sec('arrival_time')} AS arr_sec, {_sec('departure_time')} AS dep_sec "
        f"FROM {_CSV}",
        [str(gtfs_dir / "stop_times.txt")],
    )
    con.execute(
        "INSERT INTO trip_spans SELECT t.trip_id, t.service_id, t.route_id, t.direction_id, "
        "t.block_id, MIN(LEAST(st.arr_sec, st.dep_sec)), MAX(GREATEST(st.arr_sec, st.dep_sec)) "
        "FROM _trips t JOIN _stop_times st USING (trip_id) "
        "GROUP BY ALL HAVING MIN(LEAST(st.arr_sec, st.dep_sec)) IS NOT NULL"
    )

    con.execute(
        "CREATE OR REPLACE TEMP TABLE _corridor_stops "
        "(corridor_id VARCHAR, route_id VARCHAR, stop_id VARCHAR)"
    )
    corridor_stops = sorted(
        {(c.corridor_id, r, s) for c in corridors for r in c.route_ids for s in c.stop_ids}
    )
    if corridor_stops:
        con.executemany("INSERT INTO _corridor_stops VALUES (?, ?, ?)", corridor_stops)
    con.execute(
        "INSERT INTO curated_stop_times SELECT cs.corridor_id, t.trip_id, t.route_id, "
        "t.direction_id, st.stop_id, st.stop_sequence, "
        "coalesce(st.arr_sec, st.dep_sec), coalesce(st.dep_sec, st.arr_sec) "
        "FROM _trips t JOIN _stop_times st USING (trip_id) "
        "JOIN _corridor_stops cs ON cs.route_id = t.route_id AND cs.stop_id = st.stop_id "
        "WHERE coalesce(st.arr_sec, st.dep_sec) IS NOT NULL "
        "ORDER BY cs.corridor_id, t.trip_id, st.stop_sequence, st.stop_id"
    )

    stations = sorted(station_info, key=lambda s: s.station_id)
    if stations:
        con.executemany(
            "INSERT INTO station_information VALUES (?, ?, ?, ?, ?)",
            [(s.station_id, s.name, s.lat, s.lon, s.capacity) for s in stations],
        )

    stop_coords = {
        stop_id: (lat, lon)
        for stop_id, lat, lon in con.execute(
            "SELECT stop_id, stop_lat, stop_lon FROM stops "
            "WHERE stop_id IN (SELECT stop_id FROM _corridor_stops)"
        ).fetchall()
    }
    adjacency = []
    for corridor_id, stop_id in sorted({(c.corridor_id, s) for c in corridors for s in c.stop_ids}):
        if stop_id not in stop_coords:
            continue
        lat, lon = stop_coords[stop_id]
        for st in stations:
            d = haversine_m(lat, lon, st.lat, st.lon)
            if d <= adjacency_radius_m:
                adjacency.append((corridor_id, stop_id, st.station_id, d))
    if adjacency:
        con.executemany("INSERT INTO stop_station_adjacency VALUES (?, ?, ?, ?)", adjacency)

    for temp in ("_trips", "_stop_times", "_corridor_stops"):
        con.execute(f"DROP TABLE {temp}")


def load_static_gtfs(
    con: duckdb.DuckDBPyConnection,
    gtfs_source: Path | bytes,
    station_info: Sequence[StationInfoRow],
    *,
    corridors: Sequence[CuratedCorridorDef] = CURATED_CORRIDORS,
    adjacency_radius_m: float = DETECTION_CONFIG.adjacency_radius_m,
) -> dict[str, int]:
    """Replace every static table in one transaction; return row counts per table."""
    with tempfile.TemporaryDirectory() as tmp:
        gtfs_dir = extract_google_bus_zip(gtfs_source, Path(tmp))
        con.execute("BEGIN")
        try:
            _load_gtfs_tables(con, gtfs_dir, station_info, corridors, adjacency_radius_m)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    counts: dict[str, int] = {}
    for table in _STATIC_TABLES:
        row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
        counts[table] = row[0] if row else 0
    return counts


def build_static_payload(
    con: duckdb.DuckDBPyConnection,
    *,
    corridors: Sequence[CuratedCorridorDef] = CURATED_CORRIDORS,
) -> StaticPayload:
    """The one StaticPayload behind /api/static, demo static.json and the web base style."""
    stop_corridors: dict[str, set[str]] = defaultdict(set)
    for c in corridors:
        for s in c.stop_ids:
            stop_corridors[s].add(c.corridor_id)

    stop_routes: dict[str, set[str]] = defaultdict(set)
    for sid, rid in con.execute(
        "SELECT DISTINCT stop_id, route_id FROM curated_stop_times"
    ).fetchall():
        stop_routes[sid].add(rid)

    stop_rows = con.execute(
        "SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops "
        "WHERE stop_id IN (SELECT unnest(?::VARCHAR[])) ORDER BY stop_id",
        [sorted(stop_corridors)],
    ).fetchall()
    coords = {sid: (lon, lat) for sid, _, lat, lon in stop_rows}
    stops = [
        StaticStop(
            stop_id=sid,
            stop_name=name,
            lat=lat,
            lon=lon,
            corridor_ids=sorted(stop_corridors[sid]),
            route_ids=sorted(stop_routes[sid]),
        )
        for sid, name, lat, lon in stop_rows
    ]

    station_corridors: dict[str, set[str]] = defaultdict(set)
    for station_id, corridor_id in con.execute(
        "SELECT DISTINCT station_id, corridor_id FROM stop_station_adjacency"
    ).fetchall():
        station_corridors[station_id].add(corridor_id)
    station_rows = con.execute(
        "SELECT station_id, name, lat, lon, capacity FROM station_information ORDER BY station_id"
    ).fetchall()
    stations = [
        StaticStation(
            station_id=sid,
            name=name,
            lat=lat,
            lon=lon,
            capacity=capacity,
            corridor_ids=sorted(station_corridors[sid]),
        )
        for sid, name, lat, lon, capacity in station_rows
    ]

    geometries = []
    for c in corridors:
        stop_ids = [s for s in dict.fromkeys(c.stop_ids) if s in coords]
        station_ids = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT station_id FROM stop_station_adjacency "
                "WHERE corridor_id = ? ORDER BY station_id",
                [c.corridor_id],
            ).fetchall()
        ]
        trip_stops = [
            r[0]
            for r in con.execute(
                "WITH best AS (SELECT trip_id FROM curated_stop_times WHERE corridor_id = $1 "
                "GROUP BY trip_id ORDER BY count(*) DESC, trip_id LIMIT 1) "
                "SELECT cst.stop_id FROM curated_stop_times cst JOIN best USING (trip_id) "
                "WHERE cst.corridor_id = $1 ORDER BY cst.stop_sequence, cst.stop_id",
                [c.corridor_id],
            ).fetchall()
        ]
        path = [s for s in trip_stops if s in coords] or stop_ids
        geometries.append(
            StaticCorridorGeometry(
                corridor_id=c.corridor_id,
                name=c.name,
                route_ids=list(c.route_ids),
                stop_ids=stop_ids,
                station_ids=station_ids,
                coordinates=[list(coords[s]) for s in path],
            )
        )

    points = [(s.lon, s.lat) for s in stops] + [(s.lon, s.lat) for s in stations]
    if points:
        lons, lats = zip(*points, strict=True)
        bbox = (min(lons), min(lats), max(lons), max(lats))
    else:
        bbox = PHILADELPHIA_BBOX
    return StaticPayload(bbox=bbox, corridors=geometries, stops=stops, stations=stations)
