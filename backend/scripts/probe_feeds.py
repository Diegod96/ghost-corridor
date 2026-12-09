"""Phase 0 live probe of SEPTA GTFS/GTFS-RT and Indego GBFS. Hits the network; not run by pytest.

Usage: uv run --directory backend python scripts/probe_feeds.py
"""

import io
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path

import duckdb
import httpx
from google.transit import gtfs_realtime_pb2 as rt

SEPTA_RT = "https://www3.septa.org/gtfsrt/septa-pa-us"
VEHICLES_URL = f"{SEPTA_RT}/Vehicle/rtVehiclePosition.pb"
TRIP_UPDATES_URL = f"{SEPTA_RT}/Trip/rtTripUpdates.pb"
STATIC_URL = "https://www3.septa.org/developer/gtfs_public.zip"
INDEGO = "https://gbfs.bcycle.com/2/bcycle_indego"
GTFS_TABLES = ("routes", "trips", "stops", "calendar", "calendar_dates", "stop_times")


def pct(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100 * part / whole:.1f}%)" if whole else "0/0"


def scalar(con: duckdb.DuckDBPyConnection, sql: str) -> int:
    row = con.execute(sql).fetchone()
    assert row is not None
    return row[0]


def report(label: str, value: object) -> None:
    print(f"  {label:<42} {value}")


def fetch_feed(client: httpx.Client, url: str) -> rt.FeedMessage:
    feed = rt.FeedMessage()
    feed.ParseFromString(client.get(url).raise_for_status().content)
    return feed


def load_static(client: httpx.Client, con: duckdb.DuckDBPyConnection, tmp: Path) -> float:
    outer = zipfile.ZipFile(io.BytesIO(client.get(STATIC_URL).raise_for_status().content))
    zipfile.ZipFile(io.BytesIO(outer.read("google_bus.zip"))).extractall(tmp)
    start = time.perf_counter()
    for table in GTFS_TABLES:
        path = tmp / f"{table}.txt"
        if path.exists():
            con.execute(
                f"CREATE TABLE {table} AS SELECT * FROM read_csv(?, header = true, all_varchar = true)",
                [str(path)],
            )
    return time.perf_counter() - start


def main() -> None:
    now = time.time()
    con = duckdb.connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
            "memory_limit": "384MB",
            "async_threads": "2",
        },
    )
    with (
        httpx.Client(timeout=60, follow_redirects=True) as client,
        tempfile.TemporaryDirectory() as tmp,
    ):
        vehicles = fetch_feed(client, VEHICLES_URL)
        updates = fetch_feed(client, TRIP_UPDATES_URL)
        etl_seconds = load_static(client, con, Path(tmp))
        status = client.get(f"{INDEGO}/station_status.json").raise_for_status().json()
        info = client.get(f"{INDEGO}/station_information.json").raise_for_status().json()

    print("SEPTA VehiclePositions")
    vps = [e.vehicle for e in vehicles.entity if e.HasField("vehicle")]
    rt_trip_ids = {v.trip.trip_id for v in vps if v.trip.trip_id}
    report("header age (s)", round(now - vehicles.header.timestamp))
    report("vehicle entities", len(vps))
    report("with trip.trip_id", pct(sum(bool(v.trip.trip_id) for v in vps), len(vps)))
    report("with trip.start_date", pct(sum(bool(v.trip.start_date) for v in vps), len(vps)))

    print("SEPTA TripUpdates")
    tus = [e.trip_update for e in updates.entity if e.HasField("trip_update")]
    stus = [s for tu in tus for s in tu.stop_time_update]
    rt_trip_ids |= {tu.trip.trip_id for tu in tus if tu.trip.trip_id}
    sched = Counter(
        rt.TripDescriptor.ScheduleRelationship.Name(tu.trip.schedule_relationship) for tu in tus
    )
    report("header age (s)", round(now - updates.header.timestamp))
    report("trip_update entities", len(tus))
    report("stop_time_updates", len(stus))
    report("arrival.time present", pct(sum(s.arrival.HasField("time") for s in stus), len(stus)))
    report("arrival.delay present", pct(sum(s.arrival.HasField("delay") for s in stus), len(stus)))
    report("trip schedule_relationship", dict(sched))

    print("SEPTA static (google_bus.zip)")
    counts = {t: scalar(con, f"SELECT count(*) FROM {t}") for t in GTFS_TABLES}
    with_block = scalar(con, "SELECT count(*) FROM trips WHERE coalesce(block_id, '') <> ''")
    report("row counts", counts)
    report("trips with block_id", pct(with_block, counts["trips"]))
    con.execute("CREATE TABLE rt_trips (trip_id VARCHAR)")
    if rt_trip_ids:
        con.executemany("INSERT INTO rt_trips VALUES (?)", [[t] for t in sorted(rt_trip_ids)])
    matched = scalar(con, "SELECT count(*) FROM rt_trips SEMI JOIN trips USING (trip_id)")
    report("RT trip_id found in trips.txt", pct(matched, len(rt_trip_ids)))
    report("DuckDB ETL elapsed (s)", f"{etl_seconds:.2f}")

    print("Indego GBFS v2.1")
    stations = status["data"]["stations"]
    max_reported = max(s.get("last_reported", 0) for s in stations)
    report("stations (status / information)", f"{len(stations)} / {len(info['data']['stations'])}")
    report("feed age (s)", round(now - status["last_updated"]))
    report("last_updated - max(last_reported) (s)", status["last_updated"] - max_reported)
    for field in ("num_bikes_available_types", "vehicle_types_available"):
        report(f"with {field}", pct(sum(field in s for s in stations), len(stations)))


if __name__ == "__main__":
    main()
