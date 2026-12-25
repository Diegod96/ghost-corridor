# Indego 15-minute forecast validation

On held-out dates the current model has slightly lower error than the previous one and than keeping
the current count (persistence), for both bikes and docks. The gain over the previous model is
small, and its 95% intervals include zero. On the December 11 replay the error on declining windows
fell by more than half. It now equals persistence there, because the model no longer projects a
trend in any window. Routine minute-by-minute accuracy across several days is still untested.

## Model

The projection starts from the latest reported count, using the same 15-minute history window,
rebalance-jump reset and capacity clamp as before. It adds a trend only when all of these hold:

- The window has at least four changes in count, all in the same direction. The previous model
  needed two, plus a window that covered 80% of the lookback.
- At least four bikes or docks remain. Declines below that tended to reverse on the tune dates.

The trend weight starts at 0.20 (previously 0.15). From eight reports up it is 0.10 for each report
beyond five, reaching full extrapolation at 15. Every other window projects the current count.

## Held-out protocol

This split and these rules were committed before any candidate was scored.

- **Tune:** CityBikes origins before October 22, 2026, 00:00 ET (epoch `1792641600`). Tuning reads a
  copy of the file cut at that time, so no tuning outcome comes from a test date.
- **Test:** CityBikes origins from October 22, 00:00 ET to the end of the file. Only the previous model
  and one final candidate are scored on it, once each. Nothing is tuned after that.
- **Regression check:** the December 11 replay. It influenced the previous constants, so it is not
  held-out data. It is scored only after the final candidate is fixed and never used to choose it.
- **What may change:** how much of the trend is projected. The slope, net change and decline gate
  stay the same, so every candidate is scored on the same declining windows.
- **Choice:** the lowest average of bikes and docks detector-filtered MAE on the tune dates, among
  candidates that beat the previous model on both series there and still fire the seeded dock
  incidents in `test_recorded_dock_scenarios`.
- **Ship only if** the final candidate has lower detector-filtered MAE than the previous model on the
  test dates and on December 11, for both bikes and docks. Otherwise the model stays as it is.

The previous model's constants were chosen on the whole October file, test dates included. That can only
flatter that model in this comparison.

## Detector-filtered error

These rows use the detector's decline gate (`slope_per_s < 0` and `delta <= -indego_min_delta`), so
they cover the windows that can produce dock evidence. They leave out its severity, adjacency and
per-corridor steps. Each row compares the models on identical windows.

| Input | Series | Forecasts / scored | Previous MAE | Current MAE | Persistence MAE |
| --- | --- | ---: | ---: | ---: | ---: |
| Held-out CityBikes, October 22–31 | Bikes | 272 / 10,990 | 1.9662 | 1.9528 | 2.0331 |
| Held-out CityBikes, October 22–31 | Docks | 223 / 10,990 | 2.1214 | 2.0925 | 2.2377 |
| December 11 replay (regression check) | Bikes | 247 / 14,428 | 1.6163 | 0.7328 | 0.7328 |
| December 11 replay (regression check) | Docks | 249 / 14,428 | 1.9234 | 0.8835 | 0.8835 |
| Tune CityBikes, through October 21 | Bikes | 754 / 23,364 | 2.0062 | 1.9768 | 2.1260 |
| Tune CityBikes, through October 21 | Docks | 593 / 23,364 | 2.1886 | 2.1834 | 2.1990 |
| Seeded demo (synthetic) | Bikes | 25 / 14,670 | 2.1838 | 2.9855 | 4.8800 |
| Seeded demo (synthetic) | Docks | 16 / 14,670 | 1.6558 | 2.4217 | 5.7500 |

Paired improvement over the previous model, resampling whole dates (4,000 draws):

| Held-out series | Projections changed | Mean improvement | 95% interval | Dates better / worse |
| --- | ---: | ---: | ---: | ---: |
| Bikes | 80 of 272 | 0.0134 | -0.0086 to 0.0335 | 8 / 2 of 10 |
| Docks | 69 of 223 | 0.0289 | -0.0198 to 0.0640 | 6 / 3 of 10 |

The seeded demo gets worse because its ramps are built to continue, and the current model waits for
more evidence. It is synthetic and was not a ship criterion.

## Low-availability alerts

A positive means two or fewer bikes or open docks at the outcome. The model alerts when its
projection is at or below two, and persistence when the current count is. No projection means no
alert. Every scored outcome counts, including low stations that are not declining, which the decline
gate excludes. That is why filtered recall is very low.

| Input | Series | Model | TP / FP / FN / TN | Precision / recall / FPR |
| --- | --- | --- | --- | --- |
| Held-out CityBikes, October 22–31 | Bikes | Previous | 15 / 18 / 1,307 / 9,650 | 45.45% / 1.13% / 0.19% |
| Held-out CityBikes, October 22–31 | Bikes | Current | 14 / 16 / 1,308 / 9,652 | 46.67% / 1.06% / 0.17% |
| Held-out CityBikes, October 22–31 | Bikes | Persistence | 788 / 470 / 534 / 9,198 | 62.64% / 59.61% / 4.86% |
| Held-out CityBikes, October 22–31 | Docks | Previous | 11 / 6 / 623 / 10,350 | 64.71% / 1.74% / 0.06% |
| Held-out CityBikes, October 22–31 | Docks | Current | 11 / 5 / 623 / 10,351 | 68.75% / 1.74% / 0.05% |
| Held-out CityBikes, October 22–31 | Docks | Persistence | 369 / 222 / 265 / 10,134 | 62.44% / 58.20% / 2.14% |
| December 11 replay (regression check) | Bikes | Previous | 48 / 4 / 3,008 / 11,368 | 92.31% / 1.57% / 0.04% |
| December 11 replay (regression check) | Bikes | Current | 39 / 0 / 3,017 / 11,372 | 100% / 1.28% / 0% |
| December 11 replay (regression check) | Bikes | Persistence | 2,878 / 70 / 178 / 11,302 | 97.63% / 94.18% / 0.62% |
| December 11 replay (regression check) | Docks | Previous | 36 / 23 / 1,387 / 12,982 | 61.02% / 2.53% / 0.18% |
| December 11 replay (regression check) | Docks | Current | 32 / 8 / 1,391 / 12,997 | 80.00% / 2.25% / 0.06% |
| December 11 replay (regression check) | Docks | Persistence | 1,365 / 113 / 58 / 12,892 | 92.35% / 95.92% / 0.87% |

On December 11 the current model removes all 4 false bike alerts and 15 of 23 false dock alerts. It
also loses 9 of 48 true bike alerts and 4 of 36 true dock alerts.

### Were the dropped dock flags real?

The detector reports a dock when the projection is at or below 30% of capacity, or two if that is
higher. Here a flag is real when the count 15 minutes later was also at or below that level. These
are scored station windows, before the adjacency and per-corridor steps.

| Input | Series | Previous real / false | Current real / false | Dropped real / false |
| --- | --- | ---: | ---: | ---: |
| Held-out CityBikes | Bikes | 117 / 13 | 117 / 13 | 0 / 0 |
| Held-out CityBikes | Docks | 60 / 6 | 60 / 6 | 0 / 0 |
| December 11 | Bikes | 73 / 42 | 73 / 12 | 0 / 30 |
| December 11 | Docks | 52 / 60 | 52 / 8 | 0 / 52 |

All 82 flags dropped on December 11 were false. On the held-out dates the current model still
projects a trend in 139 of 495 windows, and is closer than persistence in 97 of them.

## All windows

Without the decline gate, flat and rising windows count too, and most project the current count.

| Input | Series | Forecasts / scored | Previous MAE | Current MAE | Persistence MAE |
| --- | --- | ---: | ---: | ---: | ---: |
| Held-out CityBikes, October 22–31 | Bikes | 714 / 10,990 | 1.9073 | 1.8983 | 1.9692 |
| Held-out CityBikes, October 22–31 | Docks | 715 / 10,990 | 1.8747 | 1.8704 | 1.9315 |
| December 11 replay (regression check) | Bikes | 13,076 / 14,428 | 0.3441 | 0.3076 | 0.3076 |
| December 11 replay (regression check) | Docks | 13,076 / 14,428 | 0.3424 | 0.3059 | 0.3059 |
| Tune CityBikes, through October 21 | Bikes | 2,048 / 23,364 | 1.9849 | 1.9805 | 2.0327 |
| Tune CityBikes, through October 21 | Docks | 2,047 / 23,364 | 1.9596 | 1.9507 | 2.0049 |
| Seeded demo (synthetic) | Bikes | 13,325 / 14,670 | 0.0251 | 0.0276 | 0.0351 |
| Seeded demo (synthetic) | Docks | 13,325 / 14,670 | 0.0251 | 0.0276 | 0.0351 |

## Effect on replay evidence

Counts are records across the 30 selectable frames of each replay.

| Replay | Evidence | Previous | Current |
| --- | --- | ---: | ---: |
| December 11 | Projected dock overflow | 89 | 38 |
| December 11 | Projected dock starvation | 32 | 11 |
| December 11 | Coincident pressure | 15 | 6 |
| Seeded | Projected dock overflow | 4 | 4 |
| Seeded | Projected dock starvation | 96 | 92 |
| Seeded | Coincident pressure | 18 | 18 |

All three seeded dock incidents still fire. Station 3039 first fires at 08:32 instead of 08:30, and
is medium instead of high from 08:46 (see Limits). Station 3462 projects one to three bikes instead of zero from
08:48.

The paired intervals, flag outcomes and evidence counts came from one-off scripts that are not in the
repository. The evaluator commands below reproduce the error and alert tables.

## Data

- **CityBikes `202610` export.** September 30, 20:00:24 through October 31, 19:59:31, 2026 ET. The
  source keeps a row only when a count changes. That favors active stations, leaves out unchanged
  reports, and limits scored outcomes to about 11% of candidates. Bike-share data by CityBikes
  contributors, from [CityBikes](https://data.citybik.es/).
  [Collector deduplication](https://github.com/citybikes/analytics/blob/43c2ab6c26f3d81f203034c0a397f5d9ca2e3de1/collect.py)
- **[December 11 observed replay](observed-replay.md).** One Friday evening, 18:19 to 19:18 ET, 60
  polls and 328 scored stations.
- **Seeded fixture.** December 7, 2026, 08:00–08:59 ET, 60 ticks and 326 stations.
  [Recording manifest](../fixtures/rush-hour-phl/manifest.json)
- **Bike Sharing History November export.** Its snapshots are about 12 minutes apart, so no window
  has the five reports a forecast needs. It cannot test this model.
  [Archive index](https://github.com/MaxHalford/bike-sharing-history/blob/0edbed3b6838e0d5f4df7af769fd72e5d55ab954/ARCHIVES.md)

## Limits

- **A draining station can look better as it empties.** The trend switches off below four bikes or
  docks, so the projection jumps up. Seeded station 3039 goes from 4 bikes, projected 0 (high) at
  08:45 to 3 bikes, projected 3 (medium) at 08:46. Fixing this is a new candidate and needs new
  test dates.
- The CityBikes dates barely test the four-move rule. In 1,332 of the 1,347 tune windows the count
  had already changed at least four times. The rule's real effect is on December 11.
- The search covered about 149,000 settings, many of them equivalent, on 1,347 tune windows. The
  docks gain on those dates was only 0.0052.
- The held-out set is ten late-October days of count changes. No tune window had more than 11
  reports, so the full-extrapolation end of the damping rule is constrained only by the seeded
  incidents, not by real data.
- December 11 was not used to choose the final candidate. Its published loss did prompt the idea of
  asking for more moves, so it is weaker evidence than the held-out dates.
- After the single scoring run, both models were run on the test dates again to check flag outcomes
  and review the numbers. Nothing was tuned afterwards.
- These test dates are now used. The next change needs new dates, ideally several days of
  minute-level captures.

## Reproduce

Download the source file once to the ignored `tmp/` directory. Run the evaluator offline. JSON includes aggregate results, a breakdown by Philadelphia origin date, and a `detector_filtered` section. Pass `--detector-filtered` to use the decline-filtered projection in the top-level results as well.

```sh
mkdir -p tmp/forecast-validation
curl -fL https://data.citybik.es/dumps/by-network/2026/202610-indego-stats.parquet \
  -o tmp/forecast-validation/202610-indego-stats.parquet
shasum -a 256 tmp/forecast-validation/202610-indego-stats.parquet

# Tune copy: nothing captured on or after October 22 ET.
uv run --directory backend python -c "import duckdb; duckdb.sql(\"COPY (FROM '../tmp/forecast-validation/202610-indego-stats.parquet' WHERE epoch(timestamp) < 1792641600) TO '../tmp/forecast-validation/tune.parquet'\")"
uv run --directory backend python scripts/eval_forecast.py --citybikes ../tmp/forecast-validation/tune.parquet --json
# Held-out dates.
uv run --directory backend python scripts/eval_forecast.py --citybikes ../tmp/forecast-validation/202610-indego-stats.parquet --min-as-of 1792641600 --json
# December 11, then the seeded demo.
uv run --directory backend python scripts/eval_forecast.py --fixture ../fixtures/observed-phl-2026-12-11-pm --json
uv run --directory backend python scripts/eval_forecast.py --json
```

For the previous model's numbers, run the same commands with `backend/app/forecast.py` from commit `e3ce182`.

The CityBikes file's SHA-256 is `98f456e32df2868a818533dda41cb292b70034f03063419c554648e359222898`.

The evaluator uses rows available at origin time and keeps the first received copy of each station report. Truth is a later station report measured within 60 seconds of the 15-minute target and available by the end of that interval. The closest report wins, with ties going to the earlier measurement. Closed rental or return service excludes the corresponding station series. The model uses the existing history window and thresholds, and falls back to origin bikes plus docks to clamp projections when capacity is unavailable.

For a multi-day comparison, repeat `--fixture` for chronological, non-overlapping live captures from several dates. Each capture supplies its own history and future outcomes. Report these results separately from both public archives and the seeded fixture.
