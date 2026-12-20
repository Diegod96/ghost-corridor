"""Deterministic 15-minute Indego station-series forecasts.

The projection is anchored on the latest reported count and uses an OLS trend only when the
window shows a strong, consistent directional move spanning most of the lookback. Otherwise it
falls back to persistence, which is the lower-error baseline on real station noise. No wall
clock is consulted: every value derives from the supplied `(reported, value)` points and `as_of`.
"""

import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from app.config import DETECTION_CONFIG, DetectionConfig

SeriesKind = Literal["bikes", "docks"]

# A trend is confirmed only by a one-directional series of moves covering most of the lookback
# (or every interval). Damping grows with report density up to full extrapolation.
_TREND_SPAN_FRACTION = 0.8
_TREND_CONSISTENCY = 1.0
_MIN_TREND_MOVES = 2
_DAMPING_FLOOR = 0.15
_DAMPING_REPORTS_SCALE = 10.0


@dataclass(frozen=True)
class StationForecast:
    station_id: str
    series_kind: SeriesKind
    as_of: int
    current_value: int
    projected_value: float
    slope_per_s: float
    delta: int
    report_count: int
    onset_ts: int | None
    effective_capacity: int
    rebalance_reset: bool


def _damping(window: Sequence[tuple[int, int]], config: DetectionConfig) -> float:
    """Confidence-scaled trend weight: zero unless the move is consistent over the window."""
    first_value, last_value = window[0][1], window[-1][1]
    delta = last_value - first_value
    if abs(delta) < config.indego_min_delta:
        return 0.0
    span = window[-1][0] - window[0][0]
    moves = [b[1] - a[1] for a, b in itertools.pairwise(window) if b[1] != a[1]]
    if len(moves) < _MIN_TREND_MOVES:
        return 0.0
    dense = len(moves) == len(window) - 1
    if span < _TREND_SPAN_FRACTION * config.indego_window_s and not dense:
        return 0.0
    direction = 1 if delta > 0 else -1
    consistent = sum(1 for move in moves if move * direction > 0) / len(moves)
    if consistent < _TREND_CONSISTENCY:
        return 0.0
    return min(
        1.0,
        max(
            _DAMPING_FLOOR,
            (len(window) - config.indego_min_reports) / _DAMPING_REPORTS_SCALE,
        ),
    )


def forecast_station_series(
    station_id: str,
    series_kind: SeriesKind,
    points: Sequence[tuple[int, int]],
    *,
    as_of: int,
    effective_capacity: int,
    config: DetectionConfig = DETECTION_CONFIG,
) -> StationForecast | None:
    """Forecast one station series `indego_forecast_horizon_s` past `as_of`.

    Returns None only when the window is too short to have a time span. Flat windows still emit
    a persistence projection instead of abstaining, widening forecast coverage in evaluation;
    the detector separately requires a decline before emitting low-availability evidence.
    """
    first_by_ts: dict[int, int] = {}
    for ts, value in points:
        first_by_ts.setdefault(ts, value)
    pts = sorted(first_by_ts.items())

    start, rebalance_reset = 0, False
    for i in range(1, len(pts)):
        if abs(pts[i][1] - pts[i - 1][1]) >= config.indego_rebalance_jump:
            start, rebalance_reset = i, True
    window = pts[start:]
    if len(window) < config.indego_min_reports or window[-1][0] <= window[0][0]:
        return None

    delta = window[-1][1] - window[0][1]
    t0 = window[0][0]
    xs = [float(ts - t0) for ts, _ in window]
    ys = [float(value) for _, value in window]
    mean_x, mean_y = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx
    if delta == 0 or slope == 0:
        onset_ts = None
    else:
        direction = 1 if delta > 0 else -1
        onset_ts = next(
            (
                window[i][0]
                for i in range(1, len(window))
                if (window[i][1] - window[i - 1][1]) * direction > 0
            ),
            None,
        )
    horizon_dt = as_of + config.indego_forecast_horizon_s - window[-1][0]
    damping = _damping(window, config)
    raw = window[-1][1] + damping * slope * horizon_dt
    projected = min(max(raw, 0.0), float(max(effective_capacity, 0)))

    return StationForecast(
        station_id=station_id,
        series_kind=series_kind,
        as_of=as_of,
        current_value=window[-1][1],
        projected_value=projected,
        slope_per_s=slope,
        delta=delta,
        report_count=len(window),
        onset_ts=onset_ts,
        effective_capacity=effective_capacity,
        rebalance_reset=rebalance_reset,
    )
