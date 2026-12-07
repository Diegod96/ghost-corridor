"""Offline backtest of the Indego 15-minute linear forecast against "<= N now" persistence.

For each tick `as_of` with a ground-truth tick near `as_of + horizon`, every station series
(bikes while renting, docks while returning) is forecast with `forecast_station_series` and
scored against the value the station reported by that future tick. Deterministic: rows are
read in a fixed order and no wall clock is used.

Usage: uv run --directory backend python scripts/eval_forecast.py [--fixture DIR] [--json]
"""

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

import duckdb

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.config import DETECTION_CONFIG, DetectionConfig
from app.db import load_tables_from_parquet, open_connection
from app.detector import SeriesKind, forecast_station_series

DEFAULT_FIXTURE = BACKEND_DIR.parent / "fixtures" / "rush-hour-phl"
MATCH_TOLERANCE_S = 60
_SERIES: tuple[tuple[SeriesKind, int, int], ...] = (("bikes", 1, 3), ("docks", 2, 4))

# (last_reported, bikes, docks, is_renting, is_returning, received_at)
_Row = tuple[int, int, int, bool, bool, int]


@dataclass(frozen=True)
class AlertMetrics:
    tp: int
    fp: int
    fn: int
    tn: int
    precision: float
    recall: float
    false_alarm_rate: float
    coverage: float


@dataclass(frozen=True)
class SeriesEvalResult:
    series_kind: Literal["bikes", "docks"]
    total_samples: int
    forecast_samples: int
    forecast_mae: float | None
    persistence_mae: float | None
    forecast_alerts: AlertMetrics
    naive_alerts: AlertMetrics


@dataclass(frozen=True)
class ForecastEvalReport:
    fixture_label: str
    threshold: int
    horizon_s: int
    evaluated_ticks: int
    bikes: SeriesEvalResult
    docks: SeriesEvalResult


def _ratio(num: float, den: float) -> float:
    return round(num / den, 4) if den else 0.0


def _alerts(pairs: list[tuple[bool, bool]], coverage: float) -> AlertMetrics:
    """pairs are (predicted_positive, actual_positive)."""
    tp = sum(p and a for p, a in pairs)
    fp = sum(p and not a for p, a in pairs)
    fn = sum(a and not p for p, a in pairs)
    tn = len(pairs) - tp - fp - fn
    return AlertMetrics(
        tp=tp,
        fp=fp,
        fn=fn,
        tn=tn,
        precision=_ratio(tp, tp + fp),
        recall=_ratio(tp, tp + fn),
        false_alarm_rate=_ratio(fp, fp + tn),
        coverage=round(coverage, 4),
    )


def _match_future(tick_ts: list[int], target: int) -> int | None:
    """Tick closest to target within the tolerance; ties go to the earlier tick."""
    near = [t for t in tick_ts if abs(t - target) <= MATCH_TOLERANCE_S]
    return min(near, key=lambda t: (abs(t - target), t)) if near else None


def evaluate_connection(
    con: duckdb.DuckDBPyConnection,
    *,
    threshold: int = 2,
    config: DetectionConfig = DETECTION_CONFIG,
    fixture_label: str = "in-memory",
    min_as_of: int | None = None,
    max_as_of: int | None = None,
) -> ForecastEvalReport:
    tick_ts = [
        r[0]
        for r in con.execute(
            "SELECT tick_closed_at FROM ticks ORDER BY tick_closed_at, tick_id"
        ).fetchall()
    ]
    capacities = dict(
        con.execute(
            "SELECT station_id, capacity FROM station_information ORDER BY station_id"
        ).fetchall()
    )

    # Per station: one row per last_reported (first received), plus the received_at of each.
    rows_by_station: dict[str, list[_Row]] = defaultdict(list)
    for sid, lr, bikes, docks, renting, returning, recv in con.execute(
        "SELECT station_id, last_reported, num_bikes_available, num_docks_available, "
        "is_renting, is_returning, received_at FROM station_status "
        "ORDER BY station_id, last_reported, received_at"
    ).fetchall():
        rows = rows_by_station[sid]
        if not rows or rows[-1][0] != lr:
            rows.append((lr, bikes, docks, renting, returning, recv))

    def visible(sid: str, at: int) -> list[_Row]:
        return [r for r in rows_by_station[sid] if r[5] <= at]

    # kind -> list of (current, actual, projected | None)
    samples: dict[SeriesKind, list[tuple[int, int, float | None]]] = {"bikes": [], "docks": []}
    evaluated_ticks = 0
    for as_of in tick_ts:
        if (min_as_of is not None and as_of < min_as_of) or (
            max_as_of is not None and as_of > max_as_of
        ):
            continue
        future = _match_future(tick_ts, as_of + config.indego_forecast_horizon_s)
        if future is None:
            continue
        lo = as_of - config.indego_window_s
        windows = {
            sid: w
            for sid in sorted(rows_by_station)
            if (w := [r for r in visible(sid, as_of) if lo <= r[0] <= as_of])
        }
        if not windows:
            continue
        evaluated_ticks += 1
        for sid, window in windows.items():
            truth_rows = [r for r in visible(sid, future) if r[0] <= future]
            if not truth_rows:
                continue
            truth = truth_rows[-1]
            latest = window[-1]
            cap = capacities.get(sid, 0)
            cap = cap if cap > 0 else latest[1] + latest[2]
            if cap <= 0:
                continue
            for kind, idx, flag in _SERIES:
                if not (latest[flag] and truth[flag]):
                    continue
                points = [(r[0], r[idx]) for r in window if r[flag]]
                if len(points) < config.indego_min_reports:
                    continue
                sf = forecast_station_series(
                    sid, kind, points, as_of=as_of, effective_capacity=cap, config=config
                )
                samples[kind].append((latest[idx], truth[idx], sf.projected_value if sf else None))

    def series_result(kind: SeriesKind) -> SeriesEvalResult:
        rows = samples[kind]
        total = len(rows)
        fc = [(cur, act, proj) for cur, act, proj in rows if proj is not None]
        n = len(fc)
        return SeriesEvalResult(
            series_kind=kind,
            total_samples=total,
            forecast_samples=n,
            forecast_mae=round(sum(abs(p - a) for _, a, p in fc) / n, 4) if n else None,
            persistence_mae=round(sum(abs(c - a) for c, a, _ in fc) / n, 4) if n else None,
            forecast_alerts=_alerts(
                [
                    ((float(cur) if proj is None else proj) <= threshold, act <= threshold)
                    for cur, act, proj in rows
                ],
                n / total if total else 0.0,
            ),
            naive_alerts=_alerts(
                [(cur <= threshold, act <= threshold) for cur, act, _ in rows],
                1.0 if total else 0.0,
            ),
        )

    return ForecastEvalReport(
        fixture_label=fixture_label,
        threshold=threshold,
        horizon_s=config.indego_forecast_horizon_s,
        evaluated_ticks=evaluated_ticks,
        bikes=series_result("bikes"),
        docks=series_result("docks"),
    )


def evaluate_fixture_dir(
    fixture_dir: Path,
    *,
    threshold: int = 2,
    config: DetectionConfig = DETECTION_CONFIG,
    min_as_of: int | None = None,
    max_as_of: int | None = None,
) -> ForecastEvalReport:
    con = open_connection(threads=1)
    try:
        load_tables_from_parquet(
            con, fixture_dir, tables=("ticks", "station_information", "station_status")
        )
        return evaluate_connection(
            con,
            threshold=threshold,
            config=config,
            fixture_label=fixture_dir.name,
            min_as_of=min_as_of,
            max_as_of=max_as_of,
        )
    finally:
        con.close()


def _format(report: ForecastEvalReport) -> str:
    lines = [
        (
            f"fixture={report.fixture_label} threshold<={report.threshold} "
            f"horizon={report.horizon_s}s evaluated_ticks={report.evaluated_ticks}"
        )
    ]
    for s in (report.bikes, report.docks):
        lines.append(
            f"[{s.series_kind}] samples={s.total_samples} forecast_samples={s.forecast_samples} "
            f"forecast_mae={s.forecast_mae} persistence_mae={s.persistence_mae}"
        )
        for name, m in (("linear", s.forecast_alerts), ("naive", s.naive_alerts)):
            lines.append(
                f"  {name:<6} tp={m.tp} fp={m.fp} fn={m.fn} tn={m.tn} "
                f"precision={m.precision} recall={m.recall} "
                f"false_alarm_rate={m.false_alarm_rate} coverage={m.coverage}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--threshold", type=int, default=2)
    parser.add_argument("--min-as-of", type=int, default=None)
    parser.add_argument("--max-as-of", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = evaluate_fixture_dir(
        args.fixture,
        threshold=args.threshold,
        min_as_of=args.min_as_of,
        max_as_of=args.max_as_of,
    )
    print(json.dumps(asdict(report), indent=2) if args.json else _format(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
