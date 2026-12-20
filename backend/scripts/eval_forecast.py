"""Offline Indego 15-minute backtest against persistence, per Philadelphia day and overall.

From the repository root: uv run --directory backend python scripts/eval_forecast.py --help
"""

import argparse
import json
import sys
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Literal, NamedTuple
from zoneinfo import ZoneInfo

import duckdb

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.config import DETECTION_CONFIG, DetectionConfig
from app.db import load_tables_from_parquet, open_connection
from app.forecast import SeriesKind, forecast_station_series

DEFAULT_FIXTURE = BACKEND_DIR.parent / "fixtures" / "rush-hour-phl"
MATCH_TOLERANCE_S = 60
DataSource = Literal["observed", "observed-changes", "seeded", "unclassified"]
_SERIES: tuple[SeriesKind, ...] = ("bikes", "docks")


class _Observation(NamedTuple):
    reported: int
    available: int
    bikes: int
    docks: int
    renting: bool
    returning: bool
    capacity: int


@dataclass(frozen=True)
class AlertMetrics:
    tp: int
    fp: int
    fn: int
    tn: int
    precision: float | None
    recall: float | None
    false_alarm_rate: float | None


@dataclass(frozen=True)
class SeriesEvalResult:
    series_kind: SeriesKind
    candidate_samples: int
    history_ready_samples: int
    total_samples: int
    truth_coverage: float | None
    forecast_samples: int
    forecast_coverage: float | None
    forecast_mae: float | None
    persistence_mae: float | None
    forecast_alerts: AlertMetrics
    naive_alerts: AlertMetrics


@dataclass(frozen=True)
class EvaluationPeriod:
    first_tick: int | None
    last_tick: int | None
    input_ticks: int
    evaluated_ticks: int
    candidate_stations: int
    scored_stations: int
    bikes: SeriesEvalResult
    docks: SeriesEvalResult


@dataclass(frozen=True)
class ForecastEvalReport(EvaluationPeriod):
    fixture_label: str
    source: DataSource
    threshold: int
    horizon_s: int
    truth_tolerance_s: int
    timezone: str
    days: dict[str, EvaluationPeriod]
    detector_filtered: EvaluationPeriod


def _ratio(num: float, den: int) -> float | None:
    return round(num / den, 4) if den else None


@dataclass
class _Counts:
    candidates: int = 0
    history_ready: int = 0
    scored: int = 0
    forecasts: int = 0
    forecast_error: float = 0.0
    persistence_error: float = 0.0
    # TN, FN, FP, TP
    forecast_alerts: list[int] = field(default_factory=lambda: [0] * 4)
    naive_alerts: list[int] = field(default_factory=lambda: [0] * 4)

    def score(self, current: int, actual: int, projected: float | None, threshold: int) -> None:
        self.scored += 1
        positive = int(actual <= threshold)
        self.naive_alerts[2 * int(current <= threshold) + positive] += 1
        self.forecast_alerts[
            2 * int(projected is not None and projected <= threshold) + positive
        ] += 1
        if projected is not None:
            self.forecasts += 1
            self.forecast_error += abs(actual - projected)
            self.persistence_error += abs(actual - current)

    def result(self, kind: SeriesKind) -> SeriesEvalResult:
        def alerts(counts: list[int]) -> AlertMetrics:
            tn, fn, fp, tp = counts
            return AlertMetrics(
                tp, fp, fn, tn, _ratio(tp, tp + fp), _ratio(tp, tp + fn), _ratio(fp, fp + tn)
            )

        return SeriesEvalResult(
            series_kind=kind,
            candidate_samples=self.candidates,
            history_ready_samples=self.history_ready,
            total_samples=self.scored,
            truth_coverage=_ratio(self.scored, self.candidates),
            forecast_samples=self.forecasts,
            forecast_coverage=_ratio(self.forecasts, self.scored),
            forecast_mae=_ratio(self.forecast_error, self.forecasts),
            persistence_mae=_ratio(self.persistence_error, self.forecasts),
            forecast_alerts=alerts(self.forecast_alerts),
            naive_alerts=alerts(self.naive_alerts),
        )


@dataclass
class _Period:
    ticks: set[int] = field(default_factory=set)
    scored_ticks: set[int] = field(default_factory=set)
    candidate_stations: set[str] = field(default_factory=set)
    scored_stations: set[str] = field(default_factory=set)
    series: dict[SeriesKind, _Counts] = field(
        default_factory=lambda: {kind: _Counts() for kind in _SERIES}
    )
    detector_series: dict[SeriesKind, _Counts] = field(
        default_factory=lambda: {kind: _Counts() for kind in _SERIES}
    )

    def summary(self, *, detector_filtered: bool = False) -> EvaluationPeriod:
        series = self.detector_series if detector_filtered else self.series
        return EvaluationPeriod(
            first_tick=min(self.ticks, default=None),
            last_tick=max(self.ticks, default=None),
            input_ticks=len(self.ticks),
            evaluated_ticks=len(self.scored_ticks),
            candidate_stations=len(self.candidate_stations),
            scored_stations=len(self.scored_stations),
            bikes=series["bikes"].result("bikes"),
            docks=series["docks"].result("docks"),
        )


@dataclass
class _Evaluation:
    threshold: int
    config: DetectionConfig
    min_as_of: int | None
    max_as_of: int | None
    detector_filtered: bool = False
    overall: _Period = field(default_factory=_Period)
    days: dict[str, _Period] = field(default_factory=lambda: defaultdict(_Period))
    seen_reports: dict[str, int] = field(default_factory=dict)

    def add(self, ticks: list[int], observations: Iterator[tuple]) -> None:
        cfg = self.config
        tz = ZoneInfo(cfg.timezone)
        origin_ticks: dict[int, _Period] = {}
        for tick in ticks:
            if self.min_as_of is not None and tick < self.min_as_of:
                continue
            if self.max_as_of is not None and tick > self.max_as_of:
                continue
            day = self.days[datetime.fromtimestamp(tick, tz).date().isoformat()]
            day.ticks.add(tick)
            self.overall.ticks.add(tick)
            origin_ticks[tick] = day

        for station, records in groupby(observations, key=lambda row: row[0]):
            # SQL orders by first availability. Repeated payloads keep their original value and
            # arrival time, even when the feed republishes them at a later tick.
            reports = [
                _Observation(*next(same_report)[1:])
                for _, same_report in groupby(records, key=lambda row: row[1])
            ]
            times = [r.reported for r in reports]
            seen_report = self.seen_reports.get(station, 0)
            for tick, day in origin_ticks.items():
                lo = bisect_left(times, tick - cfg.indego_window_s)
                hi = bisect_right(times, tick)
                window = [r for r in reports[lo:hi] if r.available <= tick]
                if not window:
                    continue
                current = window[-1]
                if (
                    current.reported <= seen_report
                    or tick - current.reported > cfg.indego_freshness_s
                ):
                    continue
                seen_report = current.reported
                target = tick + cfg.indego_forecast_horizon_s
                truth = _match_truth(reports, times, tick, target)
                periods = (day, self.overall)
                for kind in _SERIES:
                    if not _open(current, kind):
                        continue
                    points = [(r.reported, _value(r, kind)) for r in window if _open(r, kind)]
                    has_history = len(points) >= cfg.indego_min_reports
                    for period in periods:
                        period.candidate_stations.add(station)
                        for counts in (
                            period.series[kind],
                            period.detector_series[kind],
                        ):
                            counts.candidates += 1
                            counts.history_ready += int(has_history)
                    if truth is None or not _open(truth, kind):
                        continue
                    capacity = (
                        current.capacity if current.capacity > 0 else current.bikes + current.docks
                    )
                    forecast = (
                        forecast_station_series(
                            station,
                            kind,
                            points,
                            as_of=tick,
                            effective_capacity=capacity,
                            config=cfg,
                        )
                        if has_history and capacity > 0
                        else None
                    )
                    projected = forecast.projected_value if forecast else None
                    detector_projected = (
                        projected
                        if forecast is not None
                        and forecast.slope_per_s < 0
                        and forecast.delta <= -cfg.indego_min_delta
                        else None
                    )
                    primary_projected = detector_projected if self.detector_filtered else projected
                    for period in periods:
                        period.scored_ticks.add(tick)
                        period.scored_stations.add(station)
                        period.series[kind].score(
                            _value(current, kind),
                            _value(truth, kind),
                            primary_projected,
                            self.threshold,
                        )
                        period.detector_series[kind].score(
                            _value(current, kind),
                            _value(truth, kind),
                            detector_projected,
                            self.threshold,
                        )
            self.seen_reports[station] = seen_report

    def report(self, label: str, source: DataSource) -> ForecastEvalReport:
        summary = self.overall.summary()
        return ForecastEvalReport(
            **vars(summary),
            fixture_label=label,
            source=source,
            threshold=self.threshold,
            horizon_s=self.config.indego_forecast_horizon_s,
            truth_tolerance_s=MATCH_TOLERANCE_S,
            timezone=self.config.timezone,
            days={date: day.summary() for date, day in sorted(self.days.items())},
            detector_filtered=self.overall.summary(detector_filtered=True),
        )


def _match_truth(
    reports: list[_Observation], times: list[int], origin: int, target: int
) -> _Observation | None:
    earliest = max(origin + 1, target - MATCH_TOLERANCE_S)
    latest = target + MATCH_TOLERANCE_S
    candidates = reports[bisect_left(times, earliest) : bisect_right(times, latest)]
    return min(
        (row for row in candidates if row.available <= latest),
        key=lambda row: (abs(row.reported - target), row.reported),
        default=None,
    )


def _open(row: _Observation, kind: SeriesKind) -> bool:
    return row.renting if kind == "bikes" else row.returning


def _value(row: _Observation, kind: SeriesKind) -> int:
    return row.bikes if kind == "bikes" else row.docks


def _stream(con: duckdb.DuckDBPyConnection) -> Iterator[tuple]:
    while rows := con.fetchmany(8192):
        yield from rows


def _add_connection(evaluation: _Evaluation, con: duckdb.DuckDBPyConnection) -> None:
    ticks = [
        row[0]
        for row in con.execute("SELECT DISTINCT tick_closed_at FROM ticks ORDER BY 1").fetchall()
    ]
    rows = con.execute("""
        SELECT station_id, last_reported, greatest(received_at, tick_closed_at) AS available,
               num_bikes_available, num_docks_available, is_installed AND is_renting,
               is_installed AND is_returning, coalesce(capacity, 0)
        FROM station_status
        JOIN ticks USING (tick_id)
        LEFT JOIN station_information USING (station_id)
        WHERE last_reported > 0 AND last_reported <= received_at
          AND num_bikes_available >= 0 AND num_docks_available >= 0
        ORDER BY station_id, last_reported, available, received_at, tick_id, poll_id,
                 num_bikes_available, num_docks_available, is_installed, is_renting, is_returning
        """)
    evaluation.add(ticks, _stream(rows))


def evaluate_connection(
    con: duckdb.DuckDBPyConnection,
    *,
    threshold: int = 2,
    config: DetectionConfig = DETECTION_CONFIG,
    fixture_label: str = "in-memory",
    min_as_of: int | None = None,
    max_as_of: int | None = None,
    detector_filtered: bool = False,
) -> ForecastEvalReport:
    evaluation = _Evaluation(
        threshold, config, min_as_of, max_as_of, detector_filtered=detector_filtered
    )
    _add_connection(evaluation, con)
    return evaluation.report(fixture_label, "unclassified")


def _fixture_source(path: Path) -> DataSource:
    manifest = path / "manifest.json"
    if not manifest.is_file():
        return "unclassified"
    data = json.loads(manifest.read_text())
    notes = data.get("notes") or ""
    if notes.startswith("seed-rush-hour:"):
        return "seeded"
    if notes.startswith(("live:", "Live capture of ")):
        return "observed"
    return "unclassified"


def _evaluate_fixtures(evaluation: _Evaluation, dirs: Sequence[Path]) -> ForecastEvalReport:
    sources = {_fixture_source(path) for path in dirs}
    if len(sources) != 1:
        raise ValueError("run observed, seeded and unclassified inputs separately")
    with open_connection() as con:
        previous_end = None
        for path in dirs:
            load_tables_from_parquet(
                con, path, tables=("ticks", "station_information", "station_status")
            )
            first, last = con.execute(
                "SELECT min(tick_closed_at), max(tick_closed_at) FROM ticks"
            ).fetchall()[0]
            if first is None:
                raise ValueError(f"capture contains no ticks: {path}")
            if previous_end is not None and first <= previous_end:
                raise ValueError("supply non-overlapping captures in chronological order")
            previous_end = last
            _add_connection(evaluation, con)
    return evaluation.report(", ".join(path.name for path in dirs), sources.pop())


def evaluate_fixture_dir(
    fixture_dir: Path,
    *,
    threshold: int = 2,
    config: DetectionConfig = DETECTION_CONFIG,
    min_as_of: int | None = None,
    max_as_of: int | None = None,
    detector_filtered: bool = False,
) -> ForecastEvalReport:
    evaluation = _Evaluation(
        threshold, config, min_as_of, max_as_of, detector_filtered=detector_filtered
    )
    return _evaluate_fixtures(evaluation, [fixture_dir])


def _evaluate_archive(
    evaluation: _Evaluation, paths: Sequence[Path], *, changes_only: bool = False
) -> ForecastEvalReport:
    with open_connection() as con:
        query = (
            """
            SELECT nuid AS station_id, epoch(timestamp)::BIGINT AS captured,
                   epoch(try_cast(json_extract_string(extra, '$.last_updated')
                                  AS TIMESTAMP))::BIGINT AS reported,
                   bikes, free AS docks,
                   try_cast(json_extract_string(extra, '$.renting') AS BOOLEAN) AS can_rent,
                   try_cast(json_extract_string(extra, '$.returning') AS BOOLEAN) AS can_return,
                   coalesce(try_cast(json_extract_string(extra, '$.slots') AS BIGINT), 0) AS capacity
            FROM read_parquet(?)
            WHERE tag = 'indego' AND timestamp IS NOT NULL
            """
            if changes_only
            else """
            SELECT station_id, floor(epoch(scraped_at_utc))::BIGINT AS captured,
                   try_cast(json_extract_string(source_feature_json, '$.properties.last_reported')
                            AS BIGINT) AS reported,
                   num_bikes_available AS bikes, num_docks_available AS docks,
                   is_installed AND is_renting AS can_rent,
                   is_installed AND is_returning AS can_return,
                   coalesce(capacity, 0) AS capacity
            FROM read_parquet(?)
            WHERE city = 'philadelphia' AND provider = 'indego' AND scraped_at_utc IS NOT NULL
            """
        )
        con.execute(f"CREATE TEMP TABLE snapshots AS {query}", [[str(path) for path in paths]])
        ticks = [
            r[0]
            for r in con.execute("SELECT DISTINCT captured FROM snapshots ORDER BY 1").fetchall()
        ]
        if not ticks:
            raise ValueError("archive contains no Philadelphia Indego capture timestamps")
        rows = con.execute("""
            SELECT station_id, reported, captured, bikes, docks, can_rent, can_return, capacity
            FROM snapshots
            WHERE station_id IS NOT NULL AND reported > 0 AND reported <= captured
              AND bikes >= 0 AND docks >= 0 AND can_rent IS NOT NULL AND can_return IS NOT NULL
            ORDER BY station_id, reported, captured, bikes, docks, can_rent, can_return,
                     capacity
            """)
        evaluation.add(ticks, _stream(rows))
    return evaluation.report(
        ", ".join(path.name for path in paths), "observed-changes" if changes_only else "observed"
    )


def _format(report: ForecastEvalReport) -> str:
    lines = [
        (
            f"{report.fixture_label} ({report.source}), "
            f"{report.horizon_s}s ±{report.truth_tolerance_s}s, alerts <= {report.threshold}, "
            f"daily breakdown in {report.timezone}"
        )
    ]
    for label, period in [("overall", report), *report.days.items()]:
        lines.append(
            f"[{label}] ticks={period.input_ticks} scored_ticks={period.evaluated_ticks} "
            f"stations={period.candidate_stations} scored_stations={period.scored_stations}"
        )
        for s in (period.bikes, period.docks):
            lines.append(
                f"  {s.series_kind}: candidates={s.candidate_samples} samples={s.total_samples} "
                f"history_ready={s.history_ready_samples} "
                f"truth_coverage={s.truth_coverage} forecasts={s.forecast_samples} "
                f"forecast_coverage={s.forecast_coverage} paired_mae={s.forecast_mae} "
                f"persistence_mae={s.persistence_mae}"
            )
            for name, m in (("linear", s.forecast_alerts), ("persistence", s.naive_alerts)):
                lines.append(
                    f"    {name}: tp={m.tp} fp={m.fp} fn={m.fn} tn={m.tn} precision={m.precision} "
                    f"recall={m.recall} false_alarm_rate={m.false_alarm_rate}"
                )
    filtered = report.detector_filtered
    lines.append(
        f"[detector-filtered overall] ticks={filtered.input_ticks} "
        f"scored_ticks={filtered.evaluated_ticks} stations={filtered.candidate_stations} "
        f"scored_stations={filtered.scored_stations}"
    )
    for s in (filtered.bikes, filtered.docks):
        lines.append(
            f"  {s.series_kind}: candidates={s.candidate_samples} samples={s.total_samples} "
            f"history_ready={s.history_ready_samples} "
            f"truth_coverage={s.truth_coverage} forecasts={s.forecast_samples} "
            f"forecast_coverage={s.forecast_coverage} paired_mae={s.forecast_mae} "
            f"persistence_mae={s.persistence_mae}"
        )
        for name, m in (("linear", s.forecast_alerts), ("persistence", s.naive_alerts)):
            lines.append(
                f"    {name}: tp={m.tp} fp={m.fp} fn={m.fn} tn={m.tn} precision={m.precision} "
                f"recall={m.recall} false_alarm_rate={m.false_alarm_rate}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument(
        "--fixture",
        type=Path,
        action="append",
        help="record_fixture.py output (repeat for chronological, disjoint captures)",
    )
    inputs.add_argument(
        "--archive",
        type=Path,
        action="append",
        help="local bike-sharing-history stations-v3 Parquet (repeat for several months)",
    )
    inputs.add_argument(
        "--citybikes",
        type=Path,
        action="append",
        help="local CityBikes count-change Parquet (repeat for several months)",
    )
    parser.add_argument("--threshold", type=int, default=2)
    parser.add_argument("--min-as-of", type=int, help="first origin epoch-second (inclusive)")
    parser.add_argument("--max-as-of", type=int, help="last origin epoch-second (inclusive)")
    parser.add_argument(
        "--detector-filtered",
        action="store_true",
        help="score only projections that pass the live detector's decline gate",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if (
        args.min_as_of is not None
        and args.max_as_of is not None
        and args.min_as_of > args.max_as_of
    ):
        parser.error("--min-as-of must be at or before --max-as-of")
    evaluation = _Evaluation(
        args.threshold,
        DETECTION_CONFIG,
        args.min_as_of,
        args.max_as_of,
        detector_filtered=args.detector_filtered,
    )
    try:
        if args.archive or args.citybikes:
            report = _evaluate_archive(
                evaluation, args.archive or args.citybikes, changes_only=bool(args.citybikes)
            )
        else:
            report = _evaluate_fixtures(evaluation, args.fixture or [DEFAULT_FIXTURE])
    except (ValueError, OSError, duckdb.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(asdict(report), indent=2) if args.json else _format(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
