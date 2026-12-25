import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from app.db import export_tables_to_parquet, open_connection
from app.forecast import forecast_station_series
from scripts.eval_forecast import evaluate_connection, main

# UTC midnight is still the previous Philadelphia day.
START = int(datetime.fromisoformat("2026-11-17T00:00:00+00:00").timestamp())
ORIGIN = START + 240
TARGET = ORIGIN + 900


def _put(
    con: duckdb.DuckDBPyConnection,
    received: int,
    bikes: int,
    *,
    reported: int | None = None,
    closed: int | None = None,
    station: str = "test",
    returns: bool = True,
) -> None:
    closed = received if closed is None else closed
    tick_id = f"{station}:{closed}:{received}:{bikes}"
    con.execute("INSERT OR IGNORE INTO ticks VALUES (?, ?)", [tick_id, closed])
    con.execute(
        "INSERT INTO station_status VALUES (?, ?, ?, ?, ?, ?, ?, 0, true, true, ?, ?)",
        [
            tick_id,
            tick_id,
            received,
            station,
            bikes,
            20 - bikes,
            bikes,
            returns,
            received if reported is None else reported,
        ],
    )


def test_flat_and_inconsistent_windows_fall_back_to_persistence():
    flat = [(60 * i, 10) for i in range(5)]
    forecast = forecast_station_series(
        "flat", "bikes", flat, as_of=240, effective_capacity=20
    )
    assert forecast is not None
    assert (forecast.projected_value, forecast.delta, forecast.onset_ts) == (10.0, 0, None)

    noisy = [10, 10, 10, 9, 9, 8, 8, 8, 8, 9, 9, 8, 8, 8, 8]
    points = [(60 * i, value) for i, value in enumerate(noisy)]
    forecast = forecast_station_series(
        "noisy", "bikes", points, as_of=840, effective_capacity=20
    )
    assert forecast is not None
    assert forecast.delta == -2
    assert forecast.projected_value == forecast.current_value == 8.0


def test_consistent_full_window_trend_is_projected():
    points = [(60 * i, 40 - i) for i in range(15)]
    forecast = forecast_station_series(
        "ramp", "bikes", points, as_of=840, effective_capacity=50
    )
    assert forecast is not None
    assert forecast.current_value == 26
    assert forecast.projected_value == pytest.approx(11.0)
    assert forecast.rebalance_reset is False


@pytest.mark.parametrize(
    ("counts", "projected"),
    [
        ((12, 11, 10, 9, 8), 5.0),  # four agreeing moves: 0.2 of a 15-bike decline
        ((12, 12, 11, 10, 9), 9.0),  # three moves
        ((12, 11, 10, 11, 9, 8), 8.0),  # one move disagrees
        ((8, 7, 6, 5, 4), 1.0),  # four left
        ((7, 6, 5, 4, 3), 3.0),  # three left
    ],
)
def test_trend_needs_four_agreeing_moves_and_four_left(counts, projected):
    points = [(60 * i, value) for i, value in enumerate(counts)]
    forecast = forecast_station_series(
        "station", "bikes", points, as_of=points[-1][0], effective_capacity=20
    )
    assert forecast is not None
    assert forecast.projected_value == pytest.approx(projected)


def test_detector_filtered_evaluation_applies_decline_gate():
    with open_connection() as con:
        for i in range(5):
            _put(con, START + 60 * i, 1, station="flat")
        for i, bikes in enumerate((9, 8, 7, 6, 5)):
            _put(con, START + 60 * i, bikes, station="declining")
        _put(con, TARGET, 1, station="flat")
        _put(con, TARGET, 1, station="declining")
        report = evaluate_connection(con, min_as_of=ORIGIN, max_as_of=ORIGIN)
        filtered = evaluate_connection(
            con, min_as_of=ORIGIN, max_as_of=ORIGIN, detector_filtered=True
        )

    assert report.bikes.forecast_samples == 2
    assert report.detector_filtered.bikes.forecast_samples == 1
    assert report.detector_filtered.bikes.forecast_alerts.tp == 1
    assert report.detector_filtered.bikes.forecast_alerts.fn == 1
    assert report.detector_filtered.bikes.forecast_mae == 1.0
    assert filtered.bikes.forecast_samples == report.detector_filtered.bikes.forecast_samples
    assert filtered.detector_filtered.bikes.forecast_alerts.tp == 1


def test_duplicate_ticks_and_repeated_station_reports_do_not_add_weight():
    with open_connection() as con:
        for i in range(5):
            _put(con, START + 60 * i, 12 - 2 * i)
        _put(con, ORIGIN, 0, station="other")
        _put(con, ORIGIN + 60, 20, reported=ORIGIN)
        _put(con, TARGET, 1)
        report = evaluate_connection(con, min_as_of=ORIGIN, max_as_of=ORIGIN + 60)

    assert report.input_ticks == 2
    assert report.evaluated_ticks == 1
    bikes = report.bikes
    assert (bikes.candidate_samples, bikes.total_samples, bikes.forecast_samples) == (2, 1, 1)
    assert (bikes.forecast_mae, bikes.persistence_mae) == (1.0, 3.0)
    assert (bikes.forecast_alerts.tp, bikes.naive_alerts.fn) == (1, 1)


def test_reports_unavailable_at_origin_cannot_supply_history_or_current_value():
    with open_connection() as con:
        for i in range(4):
            _put(con, START + 60 * i, 12 - 2 * i)
        # The poll completed at the origin, but was committed under a future tick.
        _put(con, ORIGIN, 4, closed=ORIGIN + 1)
        # A clock-skewed report cannot be used, even though it is in the origin's tick.
        _put(con, ORIGIN, 0, reported=ORIGIN + 1)
        _put(con, TARGET, 1)
        report = evaluate_connection(con, min_as_of=ORIGIN, max_as_of=ORIGIN)

    bikes = report.bikes
    assert (bikes.total_samples, bikes.history_ready_samples, bikes.forecast_samples) == (1, 0, 0)
    assert bikes.naive_alerts.fn == 1
    assert bikes.naive_alerts.tp == 0
    assert bikes.persistence_mae is None


def test_truth_requires_a_fresh_measurement_and_timely_receipt():
    with open_connection() as con:
        for station in ("carried", "late", "valid", "closed_returns"):
            _put(con, ORIGIN, 9, station=station)
        _put(con, TARGET, 0, reported=TARGET - 61, station="carried")
        _put(con, TARGET + 61, 0, reported=TARGET, station="late")
        # Equal-distance labels prefer the earlier report, even if received later.
        _put(con, TARGET, 1, reported=TARGET - 30, station="valid")
        _put(con, TARGET + 30, 9, station="valid")
        _put(con, TARGET + 60, 0, station="closed_returns", returns=False)
        report = evaluate_connection(con, min_as_of=ORIGIN, max_as_of=ORIGIN)

    bikes = report.bikes
    assert (bikes.candidate_samples, bikes.total_samples, bikes.truth_coverage) == (4, 2, 0.5)
    assert bikes.forecast_samples == 0
    assert bikes.forecast_alerts.precision is None
    assert bikes.forecast_alerts.recall == 0.0
    assert bikes.forecast_alerts.fn == 2
    assert (report.docks.candidate_samples, report.docks.total_samples) == (4, 1)


def test_archive_uses_report_and_scrape_times_and_keeps_local_days(tmp_path, capsys):
    archive = tmp_path / "indego.parquet"
    with open_connection() as con:
        con.execute(
            """
            CREATE TABLE archive AS
            SELECT 'philadelphia' AS city, 'indego' AS provider, 'station' AS station_id,
                   to_timestamp(?) AS scraped_at_utc,
                   '{"properties":{"last_reported":0}}' AS source_feature_json,
                   1 AS num_bikes_available, 19 AS num_docks_available, true AS is_installed,
                   true AS is_renting, true AS is_returning, NULL::INT AS capacity,
                   'test' AS git_commit
            """,
            [START],
        )
        con.execute("DELETE FROM archive")
        for day in (0, 86_400):
            for offset, delay in ((0, 0), (900, 0), (1800, 61)):
                reported = START + day + offset
                con.execute(
                    """
                    INSERT INTO archive
                    VALUES ('philadelphia', 'indego', 'station', to_timestamp(?), ?,
                            1, 19, true, true, true, NULL, 'test')
                    """,
                    [reported + delay, json.dumps({"properties": {"last_reported": reported}})],
                )
        con.execute("COPY archive TO ? (FORMAT parquet)", [str(archive)])

    assert main(["--archive", str(archive), "--archive", str(archive), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["source"] == "observed"
    assert report["input_ticks"] == 6
    assert list(report["days"]) == ["2026-11-16", "2026-11-17"]
    for day in report["days"].values():
        assert day["bikes"]["total_samples"] == 1
        assert day["bikes"]["history_ready_samples"] == 0
        assert day["bikes"]["forecast_mae"] is None
    assert report["bikes"]["total_samples"] == 2


def test_citybikes_changes_use_provider_times_and_keep_separate_provenance(tmp_path, capsys):
    archive = tmp_path / "changes.parquet"
    with open_connection() as con:
        con.execute("""
            CREATE TABLE changes (tag VARCHAR, nuid VARCHAR, timestamp TIMESTAMP,
                                  bikes INT, free INT, extra JSON)
            """)
        for offset, delay, bikes in ((0, 0, 10), (870, 61, 1), (900, 61, 9)):
            reported = START + offset
            extra = json.dumps(
                {
                    "last_updated": datetime.fromtimestamp(reported, UTC).strftime(
                        "%Y-%m-%dT%H:%M:%S"
                    ),
                    "renting": 1,
                    "returning": 1,
                }
            )
            con.execute(
                "INSERT INTO changes VALUES ('indego', 'station', make_timestamp(?), ?, ?, ?)",
                [(reported + delay) * 1_000_000, bikes, 20 - bikes, extra],
            )
        con.execute("COPY changes TO ? (FORMAT parquet)", [str(archive)])

    assert main(["--citybikes", str(archive), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["source"] == "observed-changes"
    assert report["bikes"]["total_samples"] == 1
    assert report["bikes"]["naive_alerts"]["fn"] == 1


def _fixture(path: Path, first_tick: int, notes: str) -> Path:
    with open_connection() as con:
        _put(con, first_tick, 10)
        _put(con, first_tick + 900, 1)
        export_tables_to_parquet(
            con, path, tables=("ticks", "station_information", "station_status")
        )
    (path / "manifest.json").write_text(json.dumps({"notes": notes}))
    return path


def test_multiple_captures_keep_provenance_and_reject_overlap(tmp_path, capsys):
    one = _fixture(tmp_path / "one", START, "live: captured")
    two = _fixture(tmp_path / "two", START + 86_400, "live: captured")
    seeded = _fixture(tmp_path / "seeded", START, "seed-rush-hour: scenario")

    assert main(["--fixture", str(one), "--fixture", str(two), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["source"] == "observed"
    assert report["bikes"]["total_samples"] == 2
    assert list(report["days"]) == ["2026-11-16", "2026-11-17"]

    with pytest.raises(SystemExit, match="2"):
        main(["--fixture", str(one), "--fixture", str(one)])
    assert "non-overlapping" in capsys.readouterr().err

    with pytest.raises(SystemExit, match="2"):
        main(["--fixture", str(one), "--fixture", str(seeded)])
    assert "separately" in capsys.readouterr().err
