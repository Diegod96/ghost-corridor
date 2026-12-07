# GhostCorridor (Philadelphia)

Philadelphia transit reliability workbench detecting **SEPTA "ghost buses"** and forecasting **Indego bike-share dock starvation** in real time.

## What It Does
- **SEPTA Ghost-Bus & Bunching Detector:** Joins **SEPTA Static GTFS** schedules against **SEPTA Live GTFS-RT** vehicle positions to deterministically identify scheduled bus trips missing live GPS pings or stalled >10 minutes behind schedule, plus corridor bunching.
- **Indego Dock-Starvation Forecaster:** Polls **Indego Philadelphia GBFS** station feeds every 60 seconds into DuckDB to compute rolling 15-minute drain velocity and flag docks projected to empty or overflow.
- **Rush-Hour Replay Mode:** Includes a recorded rush-hour snapshot replay so corridor analytics and demos work reliably even off-peak.
- **Shift-Handoff Ops Copilot (Vendor-Agnostic AI):** Synthesizes corridor-level incident briefs linking SEPTA bus-service drops directly to nearby Indego dock pressure with cited routes, stop IDs, and concrete short-turn/rebalancing suggestions.

## Stack
- **Backend (`backend/`):** FastAPI + DuckDB 2.0 + `pydantic-ai-slim` (Anthropic and OpenAI, swappable via config), Python 3.12 managed by `uv`
- **Frontend (`web/`):** Vite 8 + React 19 + TanStack Router + MapLibre GL v6, typed against the backend's OpenAPI schema (`openapi-typescript`)

## Verified Free Public Data Sources (Dec 2026 — Philadelphia)
- **SEPTA GTFS-RT Vehicle Positions (no key):** `https://www3.septa.org/gtfsrt/septa-pa-us/Vehicle/rtVehiclePosition.pb`
- **SEPTA GTFS-RT Trip Updates (no key):** `https://www3.septa.org/gtfsrt/septa-pa-us/Trip/rtTripUpdates.pb`
- **SEPTA GTFS-RT Service Alerts (no key):** `https://www3.septa.org/gtfsrt/septa-pa-us/Service/rtServiceAlerts.pb`
- **SEPTA Static GTFS Schedule (no key):** `https://www3.septa.org/developer/gtfs_public.zip` (bus schedule is the nested `google_bus.zip`)
- **Indego Philadelphia GBFS v2.1 (no key):** `https://gbfs.bcycle.com/2/bcycle_indego/gbfs.json`

## Development
```sh
uv sync --directory backend && pnpm --dir web install
make dev-backend      # FastAPI on :8000
make dev-web          # Vite dev server
make export-openapi   # regenerate web/openapi.json + src/api/schema.d.ts after API changes
make verify           # ruff, ty, pytest, OpenAPI/TS drift check, web typecheck + build
make probe-feeds      # live SEPTA/Indego field-population report (network; not part of tests)
```

## Deployment
- **Static Replay Demo ($0/mo):** `web/dist` + exported replay JSON on Cloudflare Workers Static Assets (`make deploy-demo` via `cf`, matching `web/wrangler.jsonc`, built with `VITE_STATIC_DEMO=true`; zero `/api/*` backend calls; live at `https://ghost-corridor-demo.clutch-court.workers.dev`).
- **Live Mode (single origin):** one always-on Fly.io machine in `ewr` (`fly.toml`, 1 GB, `/api/health` check; live at `https://ghost-corridor.fly.dev/`). The `Dockerfile` bundles `web/dist` so FastAPI serves both the SPA and `/api/*` from one container. Use `fly deploy --ha=false` on the first deploy so Fly starts one machine instead of two.
