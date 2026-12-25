# GhostCorridor

A Philadelphia transit operations workbench that tracks SEPTA bus feeds (GTFS static and GTFS-RT) alongside Indego bike-share docks (GBFS), combining deterministic DuckDB detection with a citation-grounded shift-handoff copilot.

[![Verify](https://github.com/Diegod96/ghost-corridor/actions/workflows/verify.yml/badge.svg)](https://github.com/Diegod96/ghost-corridor/actions/workflows/verify.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Backend](https://img.shields.io/badge/Backend-FastAPI_%7C_DuckDB_2.0_%7C_pydantic--ai-0f172a)
![Frontend](https://img.shields.io/badge/Frontend-React_19_%7C_TypeScript_%7C_MapLibre_v6-1d4ed8)

**▶ [Try the Interactive Replay (No Sign-In)](https://ghost-corridor-demo.clutch-court.workers.dev)**

The **Seeded demo** simulates SEPTA vehicle positions and trip updates from the published weekday bus schedule. It uses a snapshot of Indego station data as its baseline and scripts the bus incidents and changes in dock availability shown below.

In Replay, open the recording picker in the header and choose **Observed recording** for the [December 11 evening capture](docs/observed-replay.md). Select a numbered pin repeatedly to cycle through nearby reports. The incident list also includes reports without map locations. Open a handoff brief and select a citation to return to its recorded time and evidence.

Live mode is self-hosted; there is no public live site. See [Deployment](#deployment) to run a container that polls SEPTA vehicles, trip updates, and service alerts plus Indego every 60 seconds.

![GhostCorridor replay walkthrough showing the recording picker, observed recording, numbered map pins, and cited handoff brief](docs/media/demo-walkthrough.gif)

## By the Numbers

| Metric | Value |
| --- | --- |
| SEPTA schedule input | `45,439` trip spans in the static GTFS snapshot |
| Simulated vehicle positions | `1,643` distinct trips across `1,001` simulated vehicle IDs |
| Philadelphia map coverage | `4` corridors, `254` SEPTA stops, `327` Indego stations |
| Seeded replay | `60` minutes with `30` selectable ticks after warmup |
| Observed replay | `60` minutes with `30` selectable ticks; `125` active incidents on its first selectable frame, `90` without map locations |
| Deterministic evidence kinds | `10`, produced by `5` DuckDB passes |
| Offline verification | `pytest` covers ingestion, detection, service alerts, replay, and the API. CI also runs Playwright browser tests and checks OpenAPI-to-TypeScript schema drift. |
| Demo hosting cost | `$0/mo` static replay on Cloudflare Workers |

## Jump to a Seeded Incident

| Corridor | Seeded scenario | Link |
| --- | --- | --- |
| **Market-Chestnut (Route 21)** | Suspected ghost bus (11 missed GPS polls), 20th & Sansom dock `3462` draining `14 -> 1`, and coincident pressure | [Open incident](https://ghost-corridor-demo.clutch-court.workers.dev/?mode=replay&recording=rush-hour-phl&asOf=1796650920&corridor=market-chestnut&selected=EV-GHOST-market-chestnut-963519) |
| **Broad Street (Route 16)** | Stalled bus (`13 min` late at the linked tick) and Broad & Girard dock `3039` draining | [Open incident](https://ghost-corridor-demo.clutch-court.workers.dev/?mode=replay&recording=rush-hour-phl&asOf=1796651040&corridor=broad&selected=EV-STALLED-broad-869320) |
| **Girard Ave (Route G1)** | Bus bunching pair (`45 s` apart on a `9 min` headway) | [Open incident](https://ghost-corridor-demo.clutch-court.workers.dev/?mode=replay&recording=rush-hour-phl&asOf=1796650920&corridor=girard&selected=EV-BUNCH-girard-967142-967203) |
| **Spruce-Pine (Route 12)** | Canceled trip and Foglietta Plaza dock `3049` filling (`26 -> 14` open docks) | [Open incident](https://ghost-corridor-demo.clutch-court.workers.dev/?mode=replay&recording=rush-hour-phl&asOf=1796651640&corridor=spruce-pine&selected=EV-OVERFLOW-spruce-pine-bcycle_indego_3049) |

## Architecture

```mermaid
flowchart LR
    septa["SEPTA GTFS + GTFS-RT"] --> detector
    indego["Indego GBFS"] --> detector
    detector["DuckDB 2.0 detector (5 deterministic passes)"] --> api["FastAPI + OpenAPI schema"]
    api --> ui["React 19 + MapLibre GL v6 UI"]
    api --> copilot["pydantic-ai grounded copilot (ModelRetry + template fallback)"]
    api --> exporter["Static Replay Exporter"]
    exporter --> cf["Cloudflare Workers demo ($0/mo)"]
```

## Key Engineering Decisions & Trade-offs

| Decision | Details |
| --- | --- |
| **Deterministic DuckDB detection, never guessed by an LLM** | Thresholds live in `backend/app/config.py` and are applied in `backend/app/detector.py`. `late` means more than 600 s behind schedule. `stalled` means late and less than 50 m of movement over 3 polls, outside a 150 m terminal buffer. `suspected_ghost` means 4 consecutive missing GPS polls mid-trip, after a 300 s start grace and before a 180 s end grace, skipping canceled trips and trips that still have live predictions. `bunching` fires when the predicted gap is under max(120 s, 25% of headway) on headways of 900 s or less. Indego docks get 15-minute `dock_starvation` / `dock_overflow` forecasts from `backend/app/forecast.py` that anchor on the latest count, apply a damped OLS trend only for confirmed one-directional moves, and otherwise fall back to persistence; `coincident_pressure` links bus and dock problems on the same corridor. |
| **Grounding-checked copilot that works with more than one AI vendor** | The `pydantic-ai` model is swappable (`anthropic` or `openai`) through config. `validate_brief_grounding` rejects unknown `evidence_ids`, numbers it cannot find in the evidence, and causal wording by raising `ModelRetry`. On timeout, provider error, or the per-IP and daily rate caps, it falls back to `build_template_brief`. |
| **Python and TypeScript contracts checked in CI** | `make verify` diffs FastAPI's OpenAPI schema against `web/openapi.json` and checks the `openapi-typescript` generated types, along with `ruff`, `ty`, `pytest`, `tsc`, and `vite build`. |
| **Offline rush-hour replay fixtures** | The bundled fixtures include a schedule-seeded weekday rush hour and a recorded December 11 evening capture, giving tests and the static demo repeatable Philadelphia scenarios without fetching transit feeds. |
| **One UI, two deployment targets** | A single React 19 + Vite 8 codebase keeps its state in the URL (`mode`, `recording`, `asOf`, `corridor`, `selected`). It ships either as `$0/mo` Cloudflare Workers static assets (`VITE_STATIC_DEMO=true`) or as a live-polling single-origin container (`Dockerfile` + `fly.toml`). |

## Light & Dark Interface

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/screenshot-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/media/screenshot-light.png">
  <img alt="GhostCorridor Philadelphia workbench showing the recording picker, a mapped Route 21 suspected ghost bus, and a shift-handoff brief citing Suspected ghost bus, Service gap and dock pressure, and Low bikes" src="docs/media/screenshot-dark.png">
</picture>

## Local Quickstart

Requires Python 3.12 with `uv`, and Node with `pnpm`.

```sh
uv sync --directory backend && pnpm --dir web install
make dev-backend      # FastAPI on :8000
make dev-web          # Vite dev server
make export-openapi   # regenerate web/openapi.json + src/api/schema.d.ts after API changes
make probe-feeds      # live SEPTA/Indego field-population report (network; not part of tests)
```

## Verification

```sh
make verify   # ruff, ty, pytest, OpenAPI/TS drift check, web typecheck + build
```

### Browser regression tests

After the local dependencies are installed, install Playwright's Chromium once and run the suite.

```sh
pnpm --dir web exec playwright install --only-shell chromium
make verify-browser
```

On a fresh Linux machine, add `--with-deps` to the install command to include system libraries. The `verify` workflow runs both checks on pull requests to `develop` and `main`.

Playwright builds both modes and starts its own loopback servers on ports `41773` and `41774`. Static replay uses the production exporter and both checked-in Philadelphia recordings. Live browser tests use scripted local API responses and a virtual clock for polling. The suite blocks public requests. Most tests force the WebGL fallback, and the map interaction test uses Chromium’s software renderer. The checks need no live feeds, external tiles, GPU, or provider credentials.

To run one project, use `pnpm --dir web test:e2e --project static-replay` or replace `static-replay` with `live-ui`. Failure screenshots and traces are saved under `web/test-results/` and uploaded by CI. Open a trace with `pnpm exec playwright show-trace` from `web/`, passing the path to the trace ZIP.

## Deployment

- **Static replay demo ($0/mo):** `make export-demo` builds `web/dist` with `VITE_STATIC_DEMO=true` and writes the replay JSON to `web/dist/demo`. `make deploy-demo` then ships it to Cloudflare Workers Static Assets with `cf`, with no `/api/*` backend. [Open the static replay](https://ghost-corridor-demo.clutch-court.workers.dev).
- **Self-hosted live polling:** the `Dockerfile` bundles `web/dist` so FastAPI serves the UI and `/api/*` from one container. With `MODE=live`, it polls SEPTA and Indego every 60 seconds. `fly.toml` is an optional Fly.io config for a single machine with an `/api/health` check. To use it, create an app in your own account, set `app` in `fly.toml` to its name, and run `fly deploy --ha=false`.

To run live mode locally, start the container and open `http://localhost:8000/?mode=live`:

```sh
docker build -t ghost-corridor .
docker run --rm -p 8000:8000 -e MODE=live ghost-corridor
```

In GitHub Actions, `deploy-demo` runs manually or on a `v*.*.*` tag, and `deploy-live` is manual only. Set the repository secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` for `deploy-demo`, or `FLY_API_TOKEN` for `deploy-live`. Each workflow stops before deploying if its secrets are missing.

After a real deploy, the `deploy-demo` workflow runs `backend/scripts/check_demo_deploy.py`. It compares the public `/demo/index.json` and each recording's manifest with the build, retries for about a minute, and fails on a mismatch. Frames, briefs, and static data are not compared. In a fork, add `--url` with your own demo address to that workflow step.

## Public Data Sources (no API keys)

- SEPTA GTFS-RT vehicle positions: `https://www3.septa.org/gtfsrt/septa-pa-us/Vehicle/rtVehiclePosition.pb`
- SEPTA GTFS-RT trip updates: `https://www3.septa.org/gtfsrt/septa-pa-us/Trip/rtTripUpdates.pb`
- SEPTA GTFS-RT service alerts: `https://www3.septa.org/gtfsrt/septa-pa-us/Service/rtServiceAlerts.pb`
- SEPTA static GTFS: `https://www3.septa.org/developer/gtfs_public.zip` (the bus schedule is the nested `google_bus.zip`)
- Indego GBFS v2.1: `https://gbfs.bcycle.com/2/bcycle_indego/gbfs.json`

## License

[MIT](LICENSE)
