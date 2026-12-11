"""FastAPI app: precomputed replay frames and live frames from the poller's ring buffer.

Request handlers never touch DuckDB; they only read immutable in-memory objects.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import duckdb
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic_ai.models import Model

from app import replay_export
from app.config import Settings, load_settings
from app.copilot import CopilotService, LiveModeDisabledError, apply_startup_model_guard
from app.db import SCHEMA_TABLES, DatabaseWorker, load_tables_from_parquet
from app.detector import CITYWIDE
from app.feeds import decode_indego_station_info
from app.gtfs_etl import build_static_payload, load_static_gtfs
from app.poller import LIVE_TABLES, FrameRingBuffer, LivePoller, query_duckdb_memory_mb
from app.replay_export import load_replay_recordings, resolve_default_recording_id
from app.schemas import (
    BriefRequest,
    CorridorFrame,
    FeedName,
    HealthResponse,
    ManifestTick,
    RecordingManifest,
    RecordingsIndex,
    RecordingSummary,
    ShiftBrief,
    StaticPayload,
)
from app.tick import FeedFetcher

logger = logging.getLogger(__name__)

STATIC_TABLES: tuple[str, ...] = tuple(t for t in SCHEMA_TABLES if t not in LIVE_TABLES)
STATIC_GTFS_TIMEOUT_S = 30.0
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"

StaticInitializer = Callable[[DatabaseWorker], Awaitable[None]]


@dataclass
class AppRuntime:
    settings: Settings
    copilot: CopilotService
    ring_buffer: FrameRingBuffer
    replay_manifests: Mapping[str, RecordingManifest] = MappingProxyType({})
    replay_frames: Mapping[tuple[str, int], CorridorFrame] = MappingProxyType({})
    replay_frames_by_id: Mapping[str, CorridorFrame] = MappingProxyType({})
    replay_static_payloads: Mapping[str, StaticPayload] = MappingProxyType({})
    replay_last_frames: Mapping[str, CorridorFrame] = MappingProxyType({})
    replay_db_closed: bool = False
    default_recording_id: str = ""
    live_db: DatabaseWorker | None = None
    static_payload: StaticPayload | None = None
    live_duckdb_memory_mb: float | None = None
    poller: LivePoller | None = None
    http_client: httpx.AsyncClient | None = field(default=None, repr=False)

    @property
    def duckdb_memory_mb(self) -> float | None:
        if self.poller is not None and self.poller.last_duckdb_memory_mb is not None:
            return self.poller.last_duckdb_memory_mb
        return self.live_duckdb_memory_mb


# ---------------------------------------------------------------- startup helpers


def precompute_replay(runtime: AppRuntime) -> None:
    """Fill the immutable replay maps from fixtures; the temporary DuckDB is closed inside."""
    s = runtime.settings
    bundle = replay_export.load_startup_bundle(s.fixtures_dir)
    recordings = (
        load_replay_recordings(
            s.fixtures_dir,
            threads=s.duckdb_replay_threads,
            memory_limit=s.duckdb_memory_limit,
            async_threads=s.duckdb_async_threads,
        )
        if bundle is None
        else bundle
    )
    runtime.replay_db_closed = True
    manifests: dict[str, RecordingManifest] = {}
    frames: dict[tuple[str, int], CorridorFrame] = {}
    by_id: dict[str, CorridorFrame] = {}
    statics: dict[str, StaticPayload] = {}
    last: dict[str, CorridorFrame] = {}
    for rec in recordings:
        rid = rec.manifest.recording_id
        ticks = [
            ManifestTick(
                tick_closed_at=f.as_of,
                frame_id=f.frame_id,
                frame_url=f"/api/replay/{rid}/state?asOf={f.as_of}",
            )
            for f in rec.frames
        ]
        manifests[rid] = rec.manifest.model_copy(
            update={"static_url": "/api/static", "ticks": ticks}
        )
        statics[rid] = rec.static_payload
        for f in rec.frames:
            frames[(rid, f.as_of)] = f
            by_id[f.frame_id] = f
        if rec.frames:
            last[rid] = rec.frames[-1]
    runtime.replay_manifests = MappingProxyType(manifests)
    runtime.replay_frames = MappingProxyType(frames)
    runtime.replay_frames_by_id = MappingProxyType(by_id)
    runtime.replay_static_payloads = MappingProxyType(statics)
    runtime.replay_last_frames = MappingProxyType(last)
    runtime.default_recording_id = resolve_default_recording_id(
        sorted(manifests), s.default_recording_id
    )


async def _fetch_first(client: httpx.AsyncClient, urls: list[str]) -> bytes:
    last_exc: Exception | None = None
    for url in urls:
        try:
            resp = await client.get(url, timeout=STATIC_GTFS_TIMEOUT_S)
            resp.raise_for_status()
            return resp.content
        except httpx.HTTPError as exc:
            logger.warning("static fetch failed for %s: %s", url, exc)
            last_exc = exc
    raise RuntimeError("all static sources failed") from last_exc


async def default_static_initializer(
    db: DatabaseWorker, settings: Settings, client: httpx.AsyncClient
) -> None:
    """Live SEPTA GTFS + Indego station info; falls back to the committed default fixture."""
    try:
        gtfs = await _fetch_first(
            client, [settings.septa_static_gtfs_url, settings.septa_static_gtfs_fallback_url]
        )
        stations = decode_indego_station_info(
            await _fetch_first(client, [settings.indego_station_info_url])
        )
        await db.run(lambda con: load_static_gtfs(con, gtfs, stations))
    except Exception:  # startup must survive a network outage
        fixture = settings.fixtures_dir / settings.default_recording_id
        if not (fixture / "manifest.json").is_file():
            logger.exception("live static load failed and no fixture fallback at %s", fixture)
            return
        logger.exception("live static load failed; loading static tables from %s", fixture)
        await db.run(lambda con: load_tables_from_parquet(con, fixture, STATIC_TABLES))


def _static_and_memory(con: duckdb.DuckDBPyConnection) -> tuple[StaticPayload, float | None]:
    return build_static_payload(con), query_duckdb_memory_mb(con)


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    tags = [t.strip() for t in if_none_match.split(",")]
    return "*" in tags or any(t.removeprefix("W/") == etag for t in tags)


def _code_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


# ---------------------------------------------------------------- app factory


def create_app(
    settings: Settings | None = None,
    *,
    model_override: Model | None = None,
    provider_override: str | None = None,
    model_name_override: str | None = None,
    fetchers: Mapping[FeedName, FeedFetcher] | None = None,
    static_initializer: StaticInitializer | None = None,
    start_poller: bool = True,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    cfg = settings or load_settings()
    runtime = AppRuntime(
        settings=cfg,
        copilot=CopilotService(
            cfg,
            model_override=model_override,
            provider_override=provider_override,
            model_name_override=model_name_override,
            clock=clock,
        ),
        ring_buffer=FrameRingBuffer(cfg.live_ring_buffer_size),
    )

    async def _refresh_static_payload(db: DatabaseWorker) -> None:
        static, mem = await db.run(_static_and_memory)
        runtime.static_payload, runtime.live_duckdb_memory_mb = static, mem

    async def _bootstrap_live(db: DatabaseWorker, client: httpx.AsyncClient) -> None:
        """Refresh live static tables after the port is bound, then start polling."""
        try:
            await default_static_initializer(db, cfg, client)
            await _refresh_static_payload(db)
        except Exception:
            logger.exception("live static bootstrap failed; keeping fixture static tables")
        if start_poller and runtime.poller is not None:
            runtime.poller.start()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        apply_startup_model_guard(cfg)
        await asyncio.to_thread(precompute_replay, runtime)
        bootstrap: asyncio.Task[None] | None = None
        try:
            if cfg.mode == "live":
                db = runtime.live_db = DatabaseWorker(
                    threads=cfg.duckdb_live_threads,
                    memory_limit=cfg.duckdb_memory_limit,
                    async_threads=cfg.duckdb_async_threads,
                )
                client = runtime.http_client = httpx.AsyncClient(follow_redirects=True)
                runtime.poller = LivePoller(
                    db,
                    cfg,
                    runtime.ring_buffer,
                    client=client,
                    fetchers=fetchers,
                    clock=clock,
                )
                if static_initializer is not None:
                    await static_initializer(db)
                    await _refresh_static_payload(db)
                    if start_poller:
                        runtime.poller.start()
                else:
                    # Seed from the bundled fixture so the port binds in seconds, not minutes.
                    fixture = cfg.fixtures_dir / cfg.default_recording_id
                    if (fixture / "manifest.json").is_file():
                        await db.run(
                            lambda con: load_tables_from_parquet(con, fixture, STATIC_TABLES)
                        )
                        await _refresh_static_payload(db)
                    bootstrap = asyncio.create_task(
                        _bootstrap_live(db, client), name="live-bootstrap"
                    )
            yield
        finally:
            if bootstrap is not None:
                bootstrap.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bootstrap
            if runtime.poller is not None:
                await runtime.poller.stop()
            if runtime.live_db is not None:
                runtime.live_db.close()
            if runtime.http_client is not None:
                await runtime.http_client.aclose()

    app = FastAPI(title="GhostCorridor API", version="0.1.0", lifespan=lifespan)
    app.state.runtime = runtime

    def _health_frame() -> CorridorFrame | None:
        if cfg.mode == "live":
            return runtime.ring_buffer.latest
        return runtime.replay_last_frames.get(runtime.default_recording_id)

    @app.get("/api/health")
    async def health(response: Response) -> HealthResponse:
        response.headers["Cache-Control"] = "no-store"
        frame = _health_frame()
        gate = frame.gate_status if frame else {}
        rate = gate.get("static_match_rate")
        return HealthResponse(
            status="ok",
            mode=cfg.mode,
            duckdb_version=duckdb.__version__,
            feeds=dict(frame.feed_health) if frame else {},
            static_match_rate=float(rate) if rate else None,
            schedule_mismatch=gate.get("static_match") == "schedule_mismatch",
            duckdb_memory_mb=runtime.duckdb_memory_mb,
            core_ready=frame.core_ready if frame else False,
            linkage_ready=frame.linkage_ready if frame else False,
            ring_buffer_size=len(runtime.ring_buffer),
            live=runtime.poller.health(frame) if cfg.mode == "live" and runtime.poller else None,
        )

    @app.get("/api/recordings")
    def recordings() -> RecordingsIndex:
        return RecordingsIndex(
            default_recording_id=runtime.default_recording_id,
            recordings=[
                RecordingSummary(
                    recording_id=rid, label=m.label, manifest_url=f"/api/replay/{rid}/manifest"
                )
                for rid, m in sorted(runtime.replay_manifests.items())
            ],
        )

    @app.get("/api/static", responses={404: {"description": "No static payload loaded"}})
    def static() -> StaticPayload:
        payload = (
            runtime.static_payload
            if cfg.mode == "live"
            else runtime.replay_static_payloads.get(runtime.default_recording_id)
        )
        if payload is None:
            raise _code_error(404, "static_unavailable", "no static payload is loaded")
        return payload

    @app.get(
        "/api/state",
        response_model=CorridorFrame,
        responses={304: {"description": "Not Modified"}, 404: {"description": "No live frame"}},
    )
    def state(request: Request, response: Response) -> Any:
        frame = runtime.ring_buffer.latest if cfg.mode == "live" else None
        if frame is None:
            raise _code_error(404, "no_live_frame", "no live frame has been published")
        etag = f'"{frame.frame_id}"'
        if _etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers={"ETag": etag})
        response.headers["ETag"] = etag
        return frame

    @app.get(
        "/api/replay/{recording_id}/manifest",
        responses={404: {"description": "Unknown recording"}},
    )
    def replay_manifest(recording_id: str) -> RecordingManifest:
        manifest = runtime.replay_manifests.get(recording_id)
        if manifest is None:
            raise _code_error(404, "unknown_recording", f"unknown recording {recording_id!r}")
        return manifest

    @app.get(
        "/api/replay/{recording_id}/state",
        responses={404: {"description": "Unknown recording or tick"}},
    )
    def replay_state(recording_id: str, as_of: int = Query(alias="asOf")) -> CorridorFrame:
        frame = runtime.replay_frames.get((recording_id, as_of))
        if frame is None:
            raise _code_error(404, "unknown_frame", f"no frame for {recording_id!r} at {as_of}")
        return frame

    @app.post(
        "/api/brief",
        responses={
            400: {"description": "Live mode disabled"},
            404: {"description": "Unknown corridor"},
            410: {"description": "Frame expired or unknown"},
        },
    )
    async def brief(body: BriefRequest, request: Request) -> ShiftBrief:
        if cfg.mode == "replay" and body.mode == "live":
            raise _code_error(400, "live_mode_disabled", "live briefs are disabled in replay")
        if body.mode == "live":
            frame = runtime.ring_buffer.get(body.frame_id)
        else:
            frame = runtime.replay_frames_by_id.get(body.frame_id)
            if frame is not None and body.recording_id not in (None, frame.recording_id):
                frame = None
        if frame is None:
            raise _code_error(410, "frame_expired", f"frame {body.frame_id!r} is not available")
        if body.corridor_id not in frame.corridor_ids and body.corridor_id not in (
            "all",
            CITYWIDE,
        ):
            raise _code_error(404, "unknown_corridor", f"unknown corridor {body.corridor_id!r}")
        try:
            return await runtime.copilot.generate_brief(
                frame,
                body.corridor_id,
                request_mode=body.mode,
                frame_origin=body.mode,
                client_ip=request.client.host if request.client else "unknown",
            )
        except LiveModeDisabledError as exc:
            raise _code_error(400, "live_mode_disabled", str(exc)) from exc

    # Mounted last so /api/* routes win; serves the built SPA in production.
    if WEB_DIST.is_dir():
        app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
    return app


app = create_app()
