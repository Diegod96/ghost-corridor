# AGENTS.md — ghost-corridor

## Core Rules
1. **Philadelphia First:** Scope v1 strictly to **Philadelphia** (`SEPTA` GTFS static + GTFS-RT and `Indego` GBFS). Keep transit adapters clean without prematurely building multi-city abstractions.
2. **Deterministic Detection:** Ghost-bus flags (scheduled `trip_id` minus observed GTFS-RT `trip_id`), headway bunching, and 15-minute dock drain-rate forecasts are computed deterministically in DuckDB/Python — never guessed by an LLM.
3. **Replay & Offline Tests:** Maintain a compact recorded rush-hour fixture snapshot so unit tests stay 100% offline and off-peak demos always showcase realistic traffic.
4. **Vendor-Agnostic AI:** Support ≥2 swappable LLM providers via config; never commit `.env`, API keys, raw GTFS dumps (`data/raw/`), or agent scratch (`.claude/`, `tmp/`).

## Gitflow & Delivery
- **Branches:** `main` holds released snapshots; `develop` is the ongoing integration branch.
- **Feature work:** Cut `feature/<short-name>` from `origin/develop`, open a PR targeting `develop`, verify with `make verify` (`ruff`, `ty`, `pytest`, OpenAPI + TS schema drift check, and `web` typecheck/build), and merge.
