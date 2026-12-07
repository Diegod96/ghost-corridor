import os
from pathlib import Path

import duckdb
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.schemas import HealthResponse

app = FastAPI(title="GhostCorridor API", version="0.1.0")


@app.get("/api/health")
def health() -> HealthResponse:
    return HealthResponse(
        status="ok", mode=os.getenv("MODE", "replay"), duckdb_version=duckdb.__version__
    )


# Mounted last so /api/* routes win; serves the built SPA in production.
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
if WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
