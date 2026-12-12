# Philadelphia observed replay

The `observed-phl-2026-12-11-pm` recording covers 6:19:51 to 7:18:50 p.m. EST on Friday, December 11, 2026. It has 60 ticks at one-minute polling cadence. Tick close times were 58 to 62 seconds apart. Its 30 selectable frames start at 6:49:51 p.m. after 30 minutes of warmup. The [manifest](../fixtures/observed-phl-2026-12-11-pm/manifest.json) records the feed URLs and timestamps.

Open the app with `?mode=replay&recording=observed-phl-2026-12-11-pm` to select the observed window.

## Source checks

The recorder fetched SEPTA's bus schedule `v202611220` and Indego GBFS metadata at 6:19 p.m. EST. All 180 realtime requests returned HTTP 200, decoded successfully, and provided fresh, nonempty data.

| Feed | Rows | Header age on receipt | Distinct source timestamps |
| --- | ---: | ---: | ---: |
| SEPTA vehicle positions | 62,847 | 20–25 s | 60 |
| SEPTA trip updates | 102,073 | 20–37 s | 60 |
| Indego station status | 19,740 | 0–59 s | 58 |

SEPTA distinct counts use feed headers. Indego's count uses the newest station `last_reported` per poll. The recorder also kept 96,060 stop-time updates at curated stops. Indego returned all 329 stations in each poll. Every station report was within five minutes of receipt.

The bundle is 1,709,329 bytes, down from 2,419,727 bytes with the original export and below the 3,000,000-byte limit. A bidirectional comparison of all 14 Parquet tables confirmed that compacting preserved every row, including duplicates. The four supplemental feed samples are from preflight. The two SEPTA protobuf samples retain entities for curated routes.

## Offline detector results

Both warmup gates were ready on all 30 selectable frames. The detector marked all three feeds healthy and matched 100% of assigned SEPTA vehicle trip IDs to the static schedule in every frame. All seven curated routes passed the vehicle coverage gate throughout.

| Evidence kind | Records across frames | Distinct evidence IDs |
| --- | ---: | ---: |
| SEPTA-reported cancellations | 1,794 | 75 |
| Suspected ghosts | 833 | 53 |
| Late trips | 312 | 22 |
| Late block starts | 222 | 29 |
| Bunching | 134 | 9 |
| Stalled vehicles | 92 | 14 |
| Projected dock overflow | 90 | 13 |
| Arrival prediction with GPS missing | 43 | 9 |
| Projected dock starvation | 35 | 9 |
| Coincident transit and dock pressure | 16 | 6 |

Evidence can persist across frames. Cancellations come from SEPTA trip updates. The other flags come from the detector, and field confirmation is outside this capture. Coincident pressure records an association. This Friday evening window covers one date. Weekday peak coverage requires a separate recording.

## Record another window

For a weekday peak replay, start the recorder about 30 minutes before the part of the peak you want to show. Use a unique ID and leave the initial output under `tmp/` while checking the feed and detector output.

```sh
uv run --directory backend python scripts/record_fixture.py \
  --mode live --ticks 60 --interval 60 --pre-roll-minutes 30 \
  --recording-id observed-phl-YYYY-MM-DD-am
```

Replace `YYYY-MM-DD` with the actual local date, using lowercase letters in the final ID. The recorder labels the window with its first local tick and saves both warmup and selectable ticks. Cadence is measured between fetch starts, so tick close times can vary with network latency. Indego's `last_reported` values come from the stations and may repeat across minute polls.

The recorder requires at least two distinct, fresh observations per feed and reports the quality counts in the manifest. An oversized live capture goes to an ignored `tmp/oversize-*/` directory for inspection. Before adding a replay under `fixtures/`, check the actual local window, feed status, static schedule match, detector readiness, evidence and byte count. `make verify` exercises the offline tests. This command runs the same detector used by the replay service and exports the results for inspection.

```sh
uv run --directory backend python -m app.replay_export \
  --fixtures-dir ../tmp --out ../tmp/replay-check
```
