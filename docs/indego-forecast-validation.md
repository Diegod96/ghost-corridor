# Indego 15-minute forecast validation

The linear forecast had higher error than persistence on real October 2026 Indego count-change records. It forecast on about 5.4% of the station observations with usable outcomes. Routine minute-by-minute performance across several days remains unverified. November's full-snapshot archive was too sparse for the detector's five-report minimum.

## Coverage and accuracy

Dates below use Philadelphia time. Each candidate is a distinct station observation, counted separately for bikes and open docks. Truth coverage is the share of candidates with a timely, usable outcome. Forecast coverage is the share of those outcomes for which the model produced a projection. The two mean absolute errors (MAE) in each row use the same forecasted observations.

| Input | Series | Candidates | Scored | Truth coverage | Forecasts | Forecast coverage | Linear MAE | Persistence MAE |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| CityBikes observed count changes | Bikes | 312,009 | 34,356 | 11.01% | 1,861 | 5.42% | 3.6181 | 2.1424 |
| CityBikes observed count changes | Docks | 312,009 | 34,356 | 11.01% | 1,855 | 5.40% | 3.6177 | 2.1482 |
| Bike Sharing History observed snapshots | Bikes | 1,154,150 | 3,203 | 0.28% | 0 | 0% | n/a | n/a |
| Bike Sharing History observed snapshots | Docks | 1,154,150 | 3,203 | 0.28% | 0 | 0% | n/a | n/a |
| December 11 observed replay | Bikes | 19,021 | 14,428 | 75.85% | 496 | 3.44% | 2.7725 | 0.8085 |
| December 11 observed replay | Docks | 19,021 | 14,428 | 75.85% | 486 | 3.37% | 2.7506 | 0.8086 |
| Schedule-seeded demo | Bikes | 19,560 | 14,670 | 75.00% | 41 | 0.28% | 2.3291 | 5.2195 |
| Schedule-seeded demo | Docks | 19,560 | 14,670 | 75.00% | 41 | 0.28% | 2.3291 | 5.2195 |

- **CityBikes `202610` export.** September 30, 20:00:24 through October 31, 19:59:31, 2026 ET. Scored outcomes came from 301 stations across 32 local dates, with forecasts on 31 dates. The source keeps a row when bike or dock counts change. This selects for active stations and changing endpoints, and omits fresh reports with unchanged counts. Bike-share data by CityBikes contributors and available from [CityBikes](https://data.citybik.es/). [Collector deduplication](https://github.com/citybikes/analytics/blob/43c2ab6c26f3d81f203034c0a397f5d9ca2e3de1/collect.py)
- **Bike Sharing History November export.** October 31, 20:01:23 through November 30, 18:49:32, 2026 ET. The 3,590 snapshots, usually about 12 minutes apart, yielded scored outcomes at 328 stations across seven dates (November 7, 8, 9, 17, 26, 27 and 29). Zero candidates had five usable reports in the detector's 15-minute history window. [Archive index](https://github.com/MaxHalford/bike-sharing-history/blob/0edbed3b6838e0d5f4df7af769fd72e5d55ab954/ARCHIVES.md)
- **[December 11 observed replay](observed-replay.md)** covers one Friday evening from 18:19 to 19:18 ET. The evaluator used all 60 polls, including the replay warmup. It scored outcomes at 328 stations across 44 origin ticks. Keeping the current count gave lower error than extrapolating the recent trend for both series. The original capture and the compact replay produced identical results.
- **Seeded fixture.** December 7, 2026, 08:00–08:59 ET, 60 ticks and 326 stations. The modeled ramps explain the lower paired error in this dataset. [Recording manifest](../fixtures/rush-hour-phl/manifest.json)

## Low-availability alerts

A positive means two or fewer bikes or open docks at the outcome. The linear alert requires an emitted projection at or below two. An abstention produces no alert. Persistence alerts when the current count is at or below two. Counts are TP / FP / FN / TN. These station-level metrics cover all scored outcomes, including ongoing low availability. The live product additionally applies decline, severity and corridor-adjacency gates.

| Input | Series | Linear counts | Precision / recall / FPR | Persistence counts | Precision / recall / FPR |
| --- | --- | --- | --- | --- | --- |
| CityBikes changes | Bikes | 140 / 279 / 4,448 / 29,489 | 33.41% / 3.05% / 0.94% | 2,747 / 1,580 / 1,841 / 28,188 | 63.49% / 59.87% / 5.31% |
| CityBikes changes | Docks | 63 / 147 / 1,712 / 32,434 | 30.00% / 3.55% / 0.45% | 1,029 / 649 / 746 / 31,932 | 61.32% / 57.97% / 1.99% |
| Full snapshots | Bikes | 0 / 0 / 845 / 2,358 | n/a / 0% / 0% | 825 / 30 / 20 / 2,328 | 96.49% / 97.63% / 1.27% |
| Full snapshots | Docks | 0 / 0 / 259 / 2,944 | n/a / 0% / 0% | 249 / 12 / 10 / 2,932 | 95.40% / 96.14% / 0.41% |
| December 11 observed replay | Bikes | 48 / 30 / 3,008 / 11,342 | 61.54% / 1.57% / 0.26% | 2,878 / 70 / 178 / 11,302 | 97.63% / 94.18% / 0.62% |
| December 11 observed replay | Docks | 35 / 38 / 1,388 / 12,967 | 47.95% / 2.46% / 0.29% | 1,365 / 113 / 58 / 12,892 | 92.35% / 95.92% / 0.87% |
| Seeded demo | Bikes | 11 / 0 / 3,881 / 10,778 | 100% / 0.28% / 0% | 3,870 / 0 / 22 / 10,778 | 100% / 99.43% / 0% |
| Seeded demo | Docks | 0 / 0 / 1,035 / 13,635 | n/a / 0% / 0% | 1,035 / 0 / 0 / 13,635 | 100% / 100% / 0% |

## Reproduce

Download the two source files once to the ignored `tmp/` directory. Run the evaluator offline. JSON includes aggregate results and a breakdown by Philadelphia origin date.

```sh
mkdir -p tmp/forecast-validation
curl -fL https://data.citybik.es/dumps/by-network/2026/202610-indego-stats.parquet \
  -o tmp/forecast-validation/202610-indego-stats.parquet
curl -fL https://storage.googleapis.com/bike-sharing-history/stations-v3/philadelphia/indego/2026/Nov.parquet \
  -o tmp/forecast-validation/2026-Nov.parquet
shasum -a 256 tmp/forecast-validation/*.parquet

uv run --directory backend python scripts/eval_forecast.py --citybikes ../tmp/forecast-validation/202610-indego-stats.parquet --json
uv run --directory backend python scripts/eval_forecast.py --archive ../tmp/forecast-validation/2026-Nov.parquet --json
uv run --directory backend python scripts/eval_forecast.py --fixture ../fixtures/observed-phl-2026-12-11-pm --json
uv run --directory backend python scripts/eval_forecast.py --json
```

The evaluated files have these SHA-256 hashes.

- CityBikes October: `98f456e32df2868a818533dda41cb292b70034f03063419c554648e359222898`
- Bike Sharing History November: `cb6a1c96c91e6d3bab3d2d05a6b08557f1b11bbd6c2b3cb60a36c77562da5723`

The evaluator uses rows available at origin time and keeps the first received copy of each station report. Truth is a later station report measured within 60 seconds of the 15-minute target and available by the end of that interval. The closest report wins, with ties going to the earlier measurement. Closed rental or return service excludes the corresponding station series. The model uses the existing history window and thresholds, and falls back to origin bikes plus docks to clamp projections when capacity is unavailable.

For a multi-day comparison, repeat `--fixture` for chronological, non-overlapping live captures from several dates. Each capture supplies its own history and future outcomes. Report these results separately from both public archives and the seeded fixture.
