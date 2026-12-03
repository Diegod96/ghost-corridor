# GhostCorridor (Philadelphia)

Philadelphia transit reliability workbench detecting **SEPTA "ghost buses"** and forecasting **Indego bike-share dock starvation** in real time.

## What It Does
- **SEPTA Ghost-Bus & Bunching Detector:** Joins **SEPTA Static GTFS** schedules against **SEPTA Live GTFS-RT** vehicle positions to deterministically identify scheduled bus trips missing live GPS pings or stalled >10 minutes behind schedule, plus corridor bunching.
- **Indego Dock-Starvation Forecaster:** Polls **Indego Philadelphia GBFS** station feeds every 60 seconds into DuckDB/Postgres to compute rolling 15-minute drain velocity and flag docks projected to empty or overflow.
- **Rush-Hour Replay Mode:** Includes a recorded rush-hour snapshot replay so corridor analytics and demos work reliably even off-peak.
- **Shift-Handoff Ops Copilot (Vendor-Agnostic AI):** Synthesizes corridor-level incident briefs linking SEPTA bus-service drops directly to nearby Indego dock pressure with cited routes, stop IDs, and concrete short-turn/rebalancing suggestions.

## Stack
- **Frontend:** Next.js / React + TypeScript, MapLibre GL reliability heatmap & live vehicle markers
- **Data:** Node 60s snapshot poller + DuckDB / Postgres
- **AI:** Vercel AI SDK across ≥2 swappable LLM providers

## Verified Free Public Data Sources (Dec 2026 — Philadelphia)
- **SEPTA Live GTFS-RT Vehicle Positions (no key):** `https://www3.septa.org/gtfsrt/septa-pa-us/Vehicle/print.php`
- **SEPTA Static GTFS Schedule (no key):** `https://www3.septa.org/developer/gtfs_public.zip`
- **Indego Philadelphia GBFS (no key):** `https://gbfs.bcycle.com/bcycle_indego/gbfs.json`
