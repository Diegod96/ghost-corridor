# Indego 15-minute forecast validation

The revised model anchors projections on the latest reported count, extrapolates an OLS trend only
when the window shows a sustained one-directional move, and otherwise falls back to persistence.
All-window evaluation on the October 2026 CityBikes records now beats persistence on forecasted
observations, while the December 11 observed replay narrows the previous linear model's error gap
substantially on both all-window and detector-filtered subsets. The detector still emits
low-availability evidence only for declining windows. Routine minute-by-minute performance across
several days remains unverified. The tuning constants were chosen on these same datasets, so the
full-month figures below are calibration evidence. One candidate was compared with this model on the
later October dates and not adopted, so those dates are now used.

## Model change

The previous linear model projected an OLS line 15 minutes past `as_of` for any window whose net
change was at least two bikes or docks. The revised model keeps the same 15-minute history window,
rebalance-jump reset, and capacity clamp, but anchors the projection on the latest reported count.
It applies the OLS slope only when the window spans at least 80% of the lookback (or every report
interval changed), has at least two directional moves, and every nonzero move points the same way.
Damping starts at 0.15 and grows by 0.10 per report beyond the five-report minimum, reaching full
extrapolation at 15 reports. All other windows project the current count (persistence). Flat
windows now emit that persistence projection instead of abstaining, which raises forecast coverage
in the unfiltered all-window backtest; the detector still separately requires a declining window
before emitting low-availability evidence.

## Held-out protocol

This split and these rules were committed before any candidate was scored.

- **Tune:** CityBikes origins before October 22, 2026, 00:00 ET (epoch `1792641600`). Tuning reads a
  copy of the file cut at that time, so no tuning outcome comes from a test date.
- **Test:** CityBikes origins from October 22, 00:00 ET to the end of the file. Only the current model
  and one final candidate are scored on it, once each. Nothing is tuned after that.
- **Regression check:** the December 11 replay. It influenced the current constants, so it is not
  held-out data. It is scored only after the final candidate is fixed and never used to choose it.
- **What may change:** how much of the trend is projected. The slope, net change and decline gate
  stay the same, so every candidate is scored on the same declining windows.
- **Choice:** the lowest average of bikes and docks detector-filtered MAE on the tune dates, among
  candidates that beat the current model on both series there and still fire the seeded dock
  incidents in `test_recorded_dock_scenarios`.
- **Ship only if** the final candidate has lower detector-filtered MAE than the current model on the
  test dates and on December 11, for both bikes and docks. Otherwise the model stays as it is.

The current constants were chosen on the whole October file, test dates included. That can only
flatter the current model in this comparison.

### Baseline on this split

Detector-filtered scores for the current model, which is the revised model described above.

| CityBikes dates | Series | Forecasts / scored | Forecast MAE | Persistence MAE | TP / FP / FN / TN | Precision / recall / FPR |
| --- | --- | ---: | ---: | ---: | --- | --- |
| Tune, through October 21 | Bikes | 754 / 23,364 | 2.0062 | 2.1260 | 53 / 38 / 3,213 / 20,060 | 58.24% / 1.62% / 0.19% |
| Tune, through October 21 | Docks | 593 / 23,364 | 2.1886 | 2.1990 | 15 / 12 / 1,126 / 22,211 | 55.56% / 1.31% / 0.05% |
| Test, October 22–31 | Bikes | 272 / 10,990 | 1.9662 | 2.0331 | 15 / 18 / 1,307 / 9,650 | 45.45% / 1.13% / 0.19% |
| Test, October 22–31 | Docks | 223 / 10,990 | 2.1214 | 2.2377 | 11 / 6 / 623 / 10,350 | 64.71% / 1.74% / 0.06% |

### Candidate tried and not adopted

One candidate was chosen on the tune dates and scored on the test dates. It projected a trend only
after four count changes in one direction and with at least four bikes or docks left. The trend
weight started at 0.20 instead of 0.15, and the 80% span rule was dropped.

| Detector-filtered MAE | Series | Current model | Candidate | Persistence |
| --- | --- | ---: | ---: | ---: |
| Test, October 22–31 | Bikes | 1.9662 | 1.9528 | 2.0331 |
| Test, October 22–31 | Docks | 2.1214 | 2.0925 | 2.2377 |
| December 11 (regression check) | Bikes | 1.6163 | 0.7328 | 0.7328 |
| December 11 (regression check) | Docks | 1.9234 | 0.8835 | 0.8835 |

The candidate's code is commit `6d587b2` on the `feature/forecast-holdout-model` branch. It met the
error rule above, but was not adopted for two reasons:

- **The held-out gain is within noise.** The mean improvement was 0.0134 bikes (95% interval -0.0086
  to 0.0335) and 0.0289 docks (-0.0198 to 0.0640), resampling whole dates.
- **A station could look better as it emptied.** The trend switched off below four bikes or docks, so
  the projection jumped back up. Seeded station 3039 went from 4 bikes, projected 0 (high severity)
  at 08:45 to 3 bikes, projected 3 (medium) at 08:46.

On December 11 the candidate equaled persistence because it projected no trend in any window. At the
detector's reporting level (30% of capacity, or two if higher), that removed 82 flags (30 bikes, 52
docks) from the scored declining windows. All 82 were false: the count 15 minutes later was above
that level. No flags at that level changed on the test dates. The current model's false flags on
December 11 remain a known weakness.

At the two-or-fewer level used in the alert tables, the candidate lost some true alerts too:

| Detector-filtered alerts, true / false | Series | Current model | Candidate |
| --- | --- | ---: | ---: |
| Test, October 22–31 | Bikes | 15 / 18 | 14 / 16 |
| Test, October 22–31 | Docks | 11 / 6 | 11 / 5 |
| December 11 | Bikes | 48 / 4 | 39 / 0 |
| December 11 | Docks | 36 / 23 | 32 / 8 |

Its error on the synthetic seeded demo rose from 2.1838 to 2.9855 bikes and from 1.6558 to 2.4217
docks. That was not part of the error rule.

The search covered about 149,000 settings, many of them equivalent, on 1,347 tune windows. The
search, intervals and flag outcomes came from one-off scripts that are not in the repository. Both
models were run on the test dates again to get the flag outcomes. Nothing was tuned afterwards.

**October 22–31 is now used.** The next candidate needs new test dates, ideally several days of
minute-level captures.

## Coverage and accuracy

Dates below use Philadelphia time. Each candidate is a distinct station observation, counted
separately for bikes and open docks. Truth coverage is the share of candidates with a timely,
usable outcome. Forecast coverage is the share of those outcomes for which the model produced a
projection. The two mean absolute errors (MAE) in each row use the same forecasted observations.

### All-window (unfiltered) results

These rows score every scored outcome, including flat and rising windows.

| Input | Series | Candidates | Scored | Truth coverage | Forecasts | Forecast coverage | Forecast MAE | Persistence MAE |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| CityBikes observed count changes | Bikes | 312,009 | 34,356 | 11.01% | 2,762 | 8.04% | 1.9648 | 2.0163 |
| CityBikes observed count changes | Docks | 312,009 | 34,356 | 11.01% | 2,762 | 8.04% | 1.9377 | 1.9859 |
| Bike Sharing History observed snapshots | Bikes | 1,154,150 | 3,203 | 0.28% | 0 | 0% | n/a | n/a |
| Bike Sharing History observed snapshots | Docks | 1,154,150 | 3,203 | 0.28% | 0 | 0% | n/a | n/a |
| December 11 observed replay | Bikes | 19,021 | 14,428 | 75.85% | 13,076 | 90.63% | 0.3441 | 0.3076 |
| December 11 observed replay | Docks | 19,021 | 14,428 | 75.85% | 13,076 | 90.63% | 0.3424 | 0.3059 |
| Schedule-seeded demo | Bikes | 19,560 | 14,670 | 75.00% | 13,325 | 90.83% | 0.0251 | 0.0351 |
| Schedule-seeded demo | Docks | 19,560 | 14,670 | 75.00% | 13,325 | 90.83% | 0.0251 | 0.0351 |

### Detector-filtered results

This applies the shipped detector's decline gate (`forecast.slope_per_s < 0` and
`forecast.delta <= -indego_min_delta`) before scoring, mirroring `backend/app/detector.py`'s
window filter. It does not model the detector's severity, corridor-adjacency, or per-corridor
deduplication gates, so it is a station-series view of the shipped decline window rather than a
count of live evidence records. Filtered-out outcomes are scored as abstentions for alert metrics.

| Input | Series | Forecasts / scored | Forecast coverage | Forecast MAE | Persistence MAE |
| --- | --- | ---: | ---: | ---: | ---: |
| CityBikes observed count changes | Bikes | 1,026 / 34,356 | 2.99% | 1.9956 | 2.1014 |
| CityBikes observed count changes | Docks | 816 / 34,356 | 2.38% | 2.1703 | 2.2096 |
| Bike Sharing History observed snapshots | Bikes | 0 / 3,203 | 0% | n/a | n/a |
| Bike Sharing History observed snapshots | Docks | 0 / 3,203 | 0% | n/a | n/a |
| December 11 observed replay | Bikes | 247 / 14,428 | 1.71% | 1.6163 | 0.7328 |
| December 11 observed replay | Docks | 249 / 14,428 | 1.73% | 1.9234 | 0.8835 |
| Schedule-seeded demo | Bikes | 25 / 14,670 | 0.17% | 2.1838 | 4.8800 |
| Schedule-seeded demo | Docks | 16 / 14,670 | 0.11% | 1.6558 | 5.7500 |

### Before and after the model change

**All-window (unfiltered):** these before/after MAE values compare different forecasted window
subsets, because the revised model emits persistence for flat and weak windows instead of
abstaining (observed-replay coverage rose from 3.44% to 90.63%). Use this table for the overall
backtest change, not as a fixed-window comparison.

| Input | Series | Forecast coverage (old -> new) | Forecast MAE (old -> new) | Paired persistence MAE (old -> new) |
| --- | --- | --- | --- | --- |
| CityBikes changes | Bikes | 5.42% -> 8.04% | 3.6181 -> 1.9648 | 2.1424 -> 2.0163 |
| CityBikes changes | Docks | 5.40% -> 8.04% | 3.6177 -> 1.9377 | 2.1482 -> 1.9859 |
| December 11 observed replay | Bikes | 3.44% -> 90.63% | 2.7725 -> 0.3441 | 0.8085 -> 0.3076 |
| December 11 observed replay | Docks | 3.37% -> 90.63% | 2.7506 -> 0.3424 | 0.8086 -> 0.3059 |
| Schedule-seeded demo | Bikes | 0.28% -> 90.83% | 2.3291 -> 0.0251 | 5.2195 -> 0.0351 |
| Schedule-seeded demo | Docks | 0.28% -> 90.83% | 2.3291 -> 0.0251 | 5.2195 -> 0.0351 |

**Detector-filtered:** old and new rows cover the identical declining-window subset (same forecast
counts and coverage), so these are apples-to-apples comparisons of the shipped decline window.
Persistence MAE is identical within each row by construction.

| Input | Series | Forecasts / coverage | Forecast MAE (old -> new) | Persistence MAE | Alert precision / recall / FPR (old -> new) |
| --- | --- | --- | --- | ---: | --- |
| CityBikes changes | Bikes | 1,026 / 2.99% | 3.2204 -> 1.9956 | 2.1014 | 33.09% / 3.01% / 0.94% -> 54.84% / 1.48% / 0.19% |
| CityBikes changes | Docks | 816 / 2.38% | 4.0885 -> 2.1703 | 2.2096 | 30.00% / 3.55% / 0.45% -> 59.09% / 1.46% / 0.06% |
| December 11 observed replay | Bikes | 247 / 1.71% | 2.5859 -> 1.6163 | 0.7328 | 61.54% / 1.57% / 0.26% -> 92.31% / 1.57% / 0.04% |
| December 11 observed replay | Docks | 249 / 1.73% | 2.9576 -> 1.9234 | 0.8835 | 47.95% / 2.46% / 0.29% -> 61.02% / 2.53% / 0.18% |
| Schedule-seeded demo | Bikes | 25 / 0.17% | 2.5826 -> 2.1838 | 4.8800 | 100% / 0.28% / 0% -> 100% / 0.31% / 0% |
| Schedule-seeded demo | Docks | 16 / 0.11% | 1.9331 -> 1.6558 | 5.7500 | n/a / 0% / 0% -> n/a / 0% / 0% |

- **CityBikes `202610` export.** September 30, 20:00:24 through October 31, 19:59:31, 2026 ET. Scored outcomes came from 301 stations across 32 local dates, with forecasts on 31 dates. The source keeps a row when bike or dock counts change. This selects for active stations and changing endpoints, and omits fresh reports with unchanged counts. Bike-share data by CityBikes contributors and available from [CityBikes](https://data.citybik.es/). [Collector deduplication](https://github.com/citybikes/analytics/blob/43c2ab6c26f3d81f203034c0a397f5d9ca2e3de1/collect.py)
- **Bike Sharing History November export.** October 31, 20:01:23 through November 30, 18:49:32, 2026 ET. The 3,590 snapshots, usually about 12 minutes apart, yielded scored outcomes at 328 stations across seven dates (November 7, 8, 9, 17, 26, 27 and 29). Zero candidates had five usable reports in the detector's 15-minute history window. [Archive index](https://github.com/MaxHalford/bike-sharing-history/blob/0edbed3b6838e0d5f4df7af769fd72e5d55ab954/ARCHIVES.md)
- **[December 11 observed replay](observed-replay.md)** covers one Friday evening from 18:19 to 19:18 ET. The evaluator used all 60 polls, including the replay warmup. It scored outcomes at 328 stations across 44 origin ticks. Keeping the current count gave lower error than extrapolating the recent trend for both series. The original capture and the compact replay produced identical results.
- **Seeded fixture.** December 7, 2026, 08:00–08:59 ET, 60 ticks and 326 stations. The modeled ramps explain the lower paired error in this dataset. [Recording manifest](../fixtures/rush-hour-phl/manifest.json)

## Low-availability alerts

A positive means two or fewer bikes or open docks at the outcome. The forecast alert requires an
emitted projection at or below two. An abstention produces no alert. Persistence alerts when the
current count is at or below two. Counts are TP / FP / FN / TN. These station-level metrics cover
all scored outcomes, including ongoing low availability and outcomes without enough history for a
forecast. The live product additionally applies decline, severity and corridor-adjacency gates.

### All-window (unfiltered) alerts

| Input | Series | Forecast counts | Precision / recall / FPR | Persistence counts | Precision / recall / FPR |
| --- | --- | --- | --- | --- | --- |
| CityBikes changes | Bikes | 112 / 88 / 4,476 / 29,680 | 56.00% / 2.44% / 0.30% | 2,747 / 1,580 / 1,841 / 28,188 | 63.49% / 59.87% / 5.31% |
| CityBikes changes | Docks | 50 / 37 / 1,725 / 32,544 | 57.47% / 2.82% / 0.11% | 1,029 / 649 / 746 / 31,932 | 61.32% / 57.97% / 1.99% |
| Full snapshots | Bikes | 0 / 0 / 845 / 2,358 | n/a / 0% / 0% | 825 / 30 / 20 / 2,328 | 96.49% / 97.63% / 1.27% |
| Full snapshots | Docks | 0 / 0 / 259 / 2,944 | n/a / 0% / 0% | 249 / 12 / 10 / 2,932 | 95.40% / 96.14% / 0.41% |
| December 11 observed replay | Bikes | 2,604 / 62 / 452 / 11,310 | 97.67% / 85.21% / 0.55% | 2,878 / 70 / 178 / 11,302 | 97.63% / 94.18% / 0.62% |
| December 11 observed replay | Docks | 1,191 / 125 / 232 / 12,880 | 90.50% / 83.70% / 0.96% | 1,365 / 113 / 58 / 12,892 | 92.35% / 95.92% / 0.87% |
| Seeded demo | Bikes | 3,497 / 0 / 395 / 10,778 | 100% / 89.85% / 0% | 3,870 / 0 / 22 / 10,778 | 100% / 99.43% / 0% |
| Seeded demo | Docks | 902 / 0 / 133 / 13,635 | 100% / 87.15% / 0% | 1,035 / 0 / 0 / 13,635 | 100% / 100% / 0% |

The previous linear model's all-window forecast alerts were: CityBikes bikes 140 / 279 / 4,448 /
29,489 (33.41% / 3.05% / 0.94%), docks 63 / 147 / 1,712 / 32,434 (30.00% / 3.55% / 0.45%);
observed replay bikes 48 / 30 / 3,008 / 11,342 (61.54% / 1.57% / 0.26%), docks 35 / 38 / 1,388 /
12,967 (47.95% / 2.46% / 0.29%); seeded bikes 11 / 0 / 3,881 / 10,778 (100% / 0.28% / 0%), docks
0 / 0 / 1,035 / 13,635 (n/a / 0% / 0%). Because flat low windows now emit persistence projections,
unfiltered recall rises sharply on observed replay because those outcomes are no longer abstentions;
this is why the unfiltered subset differs from the previous model.

### Detector-filtered alerts

This table uses the same detector decline gate as the detector-filtered accuracy section.

| Input | Series | Filtered alert counts | Precision / recall / FPR | Persistence counts | Precision / recall / FPR |
| --- | --- | --- | --- | --- | --- |
| CityBikes changes | Bikes | 68 / 56 / 4,520 / 29,712 | 54.84% / 1.48% / 0.19% | 2,747 / 1,580 / 1,841 / 28,188 | 63.49% / 59.87% / 5.31% |
| CityBikes changes | Docks | 26 / 18 / 1,749 / 32,563 | 59.09% / 1.46% / 0.06% | 1,029 / 649 / 746 / 31,932 | 61.32% / 57.97% / 1.99% |
| Full snapshots | Bikes | 0 / 0 / 845 / 2,358 | n/a / 0% / 0% | 825 / 30 / 20 / 2,328 | 96.49% / 97.63% / 1.27% |
| Full snapshots | Docks | 0 / 0 / 259 / 2,944 | n/a / 0% / 0% | 249 / 12 / 10 / 2,932 | 95.40% / 96.14% / 0.41% |
| December 11 observed replay | Bikes | 48 / 4 / 3,008 / 11,368 | 92.31% / 1.57% / 0.04% | 2,878 / 70 / 178 / 11,302 | 97.63% / 94.18% / 0.62% |
| December 11 observed replay | Docks | 36 / 23 / 1,387 / 12,982 | 61.02% / 2.53% / 0.18% | 1,365 / 113 / 58 / 12,892 | 92.35% / 95.92% / 0.87% |
| Seeded demo | Bikes | 12 / 0 / 3,880 / 10,778 | 100% / 0.31% / 0% | 3,870 / 0 / 22 / 10,778 | 100% / 99.43% / 0% |
| Seeded demo | Docks | 0 / 0 / 1,035 / 13,635 | n/a / 0% / 0% | 1,035 / 0 / 0 / 13,635 | 100% / 100% / 0% |

## Limitations and tuning honesty

- The constants `0.8` (span fraction), `1.0` (move consistency), `0.15` (damping floor), and `10`
  (reports per damping step) were chosen by inspecting these same evaluated datasets. They saw
  every October date, so even the test-date baseline above is not an unbiased estimate for this
  model.
- On the unfiltered December 11 observed replay the revised model still has slightly higher MAE
  than persistence (0.3441 vs 0.3076 bikes; 0.3424 vs 0.3059 docks). On the identical
  detector-filtered declining windows it also remains above persistence (1.6163 vs 0.7328 bikes;
  1.9234 vs 0.8835 docks), though it substantially improves on the previous linear model
  (2.5859 and 2.9576). Real minute-level counts are close to a random walk, so trend extrapolation
  adds a penalty on declining windows that revert.
- On CityBikes the detector-filtered subset beats persistence on both series (1.9956 vs 2.1014
  bikes; 2.1703 vs 2.2096 docks) and improves alert precision over the previous linear model, but
  changes-only coverage is only 2.99% / 2.38% for filtered forecasts, keeping alert recall low.
- Quiet stations with fewer than five reports abstain; a production feed that reports unchanged
  counts frequently does not face that cap, as the observed replay's 90.63% all-window coverage
  shows.
- The seeded demo is synthetic and only validates the ramp scenarios; it is not evidence of
  minute-by-minute accuracy on live traffic.

## Reproduce

Download the two source files once to the ignored `tmp/` directory. Run the evaluator offline. JSON includes aggregate results, a breakdown by Philadelphia origin date, and a `detector_filtered` section. Pass `--detector-filtered` to use the decline-filtered projection in the top-level results as well.

```sh
mkdir -p tmp/forecast-validation
curl -fL https://data.citybik.es/dumps/by-network/2026/202610-indego-stats.parquet \
  -o tmp/forecast-validation/202610-indego-stats.parquet
curl -fL https://storage.googleapis.com/bike-sharing-history/stations-v3/philadelphia/indego/2026/Nov.parquet \
  -o tmp/forecast-validation/2026-Nov.parquet
shasum -a 256 tmp/forecast-validation/*.parquet

uv run --directory backend python scripts/eval_forecast.py --citybikes ../tmp/forecast-validation/202610-indego-stats.parquet --json
# Tune copy: nothing captured on or after October 22 ET. Then the test dates.
uv run --directory backend python -c "import duckdb; duckdb.sql(\"COPY (FROM '../tmp/forecast-validation/202610-indego-stats.parquet' WHERE epoch(timestamp) < 1792641600) TO '../tmp/forecast-validation/tune.parquet'\")"
uv run --directory backend python scripts/eval_forecast.py --citybikes ../tmp/forecast-validation/tune.parquet --json
uv run --directory backend python scripts/eval_forecast.py --citybikes ../tmp/forecast-validation/202610-indego-stats.parquet --min-as-of 1792641600 --json
uv run --directory backend python scripts/eval_forecast.py --archive ../tmp/forecast-validation/2026-Nov.parquet --json
uv run --directory backend python scripts/eval_forecast.py --fixture ../fixtures/observed-phl-2026-12-11-pm --json
uv run --directory backend python scripts/eval_forecast.py --json
# Same inputs with the detector decline gate as the top-level report:
uv run --directory backend python scripts/eval_forecast.py --fixture ../fixtures/observed-phl-2026-12-11-pm --detector-filtered --json
```

The evaluated files have these SHA-256 hashes.

- CityBikes October: `98f456e32df2868a818533dda41cb292b70034f03063419c554648e359222898`
- Bike Sharing History November: `cb6a1c96c91e6d3bab3d2d05a6b08557f1b11bbd6c2b3cb60a36c77562da5723`

The evaluator uses rows available at origin time and keeps the first received copy of each station report. Truth is a later station report measured within 60 seconds of the 15-minute target and available by the end of that interval. The closest report wins, with ties going to the earlier measurement. Closed rental or return service excludes the corresponding station series. The model uses the existing history window and thresholds, and falls back to origin bikes plus docks to clamp projections when capacity is unavailable.

For a multi-day comparison, repeat `--fixture` for chronological, non-overlapping live captures from several dates. Each capture supplies its own history and future outcomes. Report these results separately from both public archives and the seeded fixture.
