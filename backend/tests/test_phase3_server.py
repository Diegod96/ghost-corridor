"""Phase 3 server: copilot grounding, per-request AI policy, HTTP routes, poller, static export.

Fully offline. LLM calls go to pydantic-ai `FunctionModel` (which never checks
ALLOW_MODEL_REQUESTS); app/policy/HTTP tests use a 2-tick Parquet bundle built in tmp from the
committed fixture, and one module-scoped group exercises the shipped recordings.
"""

import asyncio
import json
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel

from app import main as app_main
from app import poller as poller_module
from app import replay_export
from app.config import Settings
from app.copilot import (
    CopilotService,
    LiveModeDisabledError,
    apply_startup_model_guard,
    build_model,
    build_template_brief,
    validate_brief_grounding,
    verified_numerals,
)
from app.db import (
    DatabaseWorker,
    export_tables_to_parquet,
    load_tables_from_parquet,
    open_connection,
)
from app.detector import compute_frame
from app.feeds import FeedFetchOutcome, fetch_feed
from app.gtfs_etl import build_static_payload
from app.main import STATIC_TABLES, AppRuntime, create_app
from app.poller import LivePoller, prune_live_history
from app.replay_export import export_replay_bundle, load_replay_recordings
from app.schemas import (
    CorridorFrame,
    FeedName,
    HealthResponse,
    LiveHealth,
    RecordingManifest,
    RecordingsIndex,
    ShiftBrief,
    StaticPayload,
)
from app.tick import FEED_ORDER, FeedFetcher, TickResult

BACKEND = Path(__file__).resolve().parents[1]
REAL_FIXTURES_DIR = BACKEND.parent / "fixtures"
REAL_ID = "rush-hour-phl"
OBSERVED_ID = "observed-phl-2026-12-11-pm"
REAL_MANIFEST = RecordingManifest.model_validate_json(
    (REAL_FIXTURES_DIR / REAL_ID / "manifest.json").read_text()
)
TINY_ID = "tiny-phl"
TINY_TICKS = [t.tick_closed_at for t in REAL_MANIFEST.ticks[-2:]]
LIVE_T0 = REAL_MANIFEST.ticks[-1].tick_closed_at + 60
CAUSAL_WORDS = ("caused_by", "because of", "because", "caused", "cause")


def canonical(data: Any) -> str:
    """Independent restatement of the exporter's canonical JSON formatting."""
    if isinstance(data, BaseModel):
        data = data.model_dump(mode="json")
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


@pytest.fixture(autouse=True)
def _restore_model_request_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """ALLOW_MODEL_REQUESTS is process-global; every test gets it restored afterwards."""
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", models.ALLOW_MODEL_REQUESTS)


# --- shared fixtures and helpers --------------------------------------------------------------


@pytest.fixture(scope="session")
def tiny_fixtures(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A fixtures dir holding one 2-tick recording exported from the committed tables."""
    root = tmp_path_factory.mktemp("fixtures")
    con = open_connection(threads=1)
    try:
        load_tables_from_parquet(con, REAL_FIXTURES_DIR / REAL_ID)
        export_tables_to_parquet(con, root / TINY_ID)
    finally:
        con.close()
    ticks = [
        t.model_copy(update={"frame_id": f"{TINY_ID}:{t.tick_closed_at}"})
        for t in REAL_MANIFEST.ticks[-2:]
    ]
    manifest = REAL_MANIFEST.model_copy(
        update={
            "recording_id": TINY_ID,
            "label": "Tiny PHL",
            "first_selectable_as_of": TINY_TICKS[0],
            "last_selectable_as_of": TINY_TICKS[-1],
            "tick_count": len(ticks),
            "selectable_tick_count": len(ticks),
            "ticks": ticks,
        }
    )
    (root / TINY_ID / "manifest.json").write_text(manifest.model_dump_json(indent=2))
    return root


@pytest.fixture(scope="session")
def tiny_frames(tiny_fixtures: Path) -> list[CorridorFrame]:
    [rec] = load_replay_recordings(tiny_fixtures)
    return list(rec.frames)


@pytest.fixture
def frame(tiny_frames: list[CorridorFrame]) -> CorridorFrame:
    return tiny_frames[-1]


@pytest.fixture
def empty_fixtures(tmp_path: Path) -> Path:
    (tmp_path / "no-recordings").mkdir()
    return tmp_path / "no-recordings"


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _prompt_request(messages: list[ModelMessage]) -> dict[str, Any]:
    for msg in messages:
        if isinstance(msg, ModelRequest):
            for part in msg.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    return json.loads(part.content.split("\n", 1)[1])
    raise AssertionError("no user prompt in messages")


class ScriptedLLM:
    """FunctionModel whose n-th call returns steps[n] (the last step repeats).

    A dict step is merged over a grounded default brief built from the prompt's evidence;
    an exception step is raised. `before` runs at the start of every call.
    """

    def __init__(
        self,
        *steps: dict[str, Any] | BaseException,
        before: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.steps = steps or ({},)
        self.before = before
        self.calls = 0
        self.allow_flags: list[bool] = []
        self.model = FunctionModel(self._respond)

    async def _respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        self.allow_flags.append(models.ALLOW_MODEL_REQUESTS)
        if self.before is not None:
            await self.before()
        if isinstance(step, BaseException):
            raise step
        req = _prompt_request(messages)
        args = {
            # Identity fields are deliberately wrong: the output validator must overwrite them.
            "frame_id": "model-invented",
            "corridor_id": "model-invented",
            "as_of": 0,
            "source": "template",
            "provider": "spoofed",
            "model": "spoofed",
            "headline": "Corridor handoff update",
            "summary": "Bus service gaps are associated with lower bike availability here.",
            "actions": ["Confirm in-service trips with dispatch."],
            "evidence_ids": [e["evidence_id"] for e in req["evidence"]][:1],
            **step,
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])


def _service(llm: ScriptedLLM | None, **overrides: Any) -> CopilotService:
    settings = replace(Settings(mode="live"), **overrides)
    if llm is None:
        return CopilotService(settings)
    return CopilotService(
        settings,
        model_override=llm.model,
        provider_override="test-provider",
        model_name_override="test-model",
    )


def _live_brief(svc: CopilotService, frame: CorridorFrame, corridor_id: str) -> ShiftBrief:
    return asyncio.run(
        svc.generate_brief(frame, corridor_id, request_mode="live", frame_origin="live")
    )


def _failing_fetchers(clock: Clock) -> dict[FeedName, FeedFetcher]:
    def make(feed: FeedName) -> FeedFetcher:
        async def fetch() -> FeedFetchOutcome:
            t = int(clock())
            return FeedFetchOutcome(feed, t, t, 503, False, "http_503", None)

        return fetch

    return {f: make(f) for f in FEED_ORDER}


def _static_from(fixtures: Path) -> Callable[[DatabaseWorker], Awaitable[None]]:
    async def init(db: DatabaseWorker) -> None:
        await db.run(lambda con: load_tables_from_parquet(con, fixtures / TINY_ID, STATIC_TABLES))

    return init


def _live_app(
    replay_dir: Path,
    static_dir: Path,
    clock: Clock,
    llm: ScriptedLLM | None = None,
    **overrides: Any,
) -> FastAPI:
    settings = replace(Settings(mode="live", fixtures_dir=replay_dir), **overrides)
    return create_app(
        settings,
        model_override=llm.model if llm else None,
        provider_override="test-provider",
        model_name_override="test-model",
        fetchers=_failing_fetchers(clock),
        static_initializer=_static_from(static_dir),
        start_poller=False,
        clock=clock,
    )


def _replay_app(fixtures: Path, llm: ScriptedLLM | None = None, **overrides: Any) -> FastAPI:
    settings = replace(
        Settings(mode="replay", fixtures_dir=fixtures, default_recording_id=TINY_ID), **overrides
    )
    return create_app(
        settings,
        model_override=llm.model if llm else None,
        provider_override="test-provider",
        model_name_override="test-model",
    )


def runtime_of(app: FastAPI) -> AppRuntime:
    return app.state.runtime


@asynccontextmanager
async def serving(app: FastAPI) -> AsyncGenerator[None]:
    async with app.router.lifespan_context(app):
        yield


def client_for(app: FastAPI, ip: str = "10.0.0.1") -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(ip, 4321))
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def _tick(app: FastAPI, clock: Clock) -> CorridorFrame:
    poller = runtime_of(app).poller
    assert poller is not None
    frame = await poller.poll_once()
    assert frame is not None
    clock.t += 60
    return frame


def _brief_body(frame: CorridorFrame, mode: str, corridor_id: str = "all") -> dict[str, Any]:
    return {"mode": mode, "frame_id": frame.frame_id, "corridor_id": corridor_id}


# --- 1. Copilot grounding, retries and fallbacks ----------------------------------------------


def test_invalid_evidence_id_then_valid_retry_returns_llm_brief(frame: CorridorFrame):
    llm = ScriptedLLM({"evidence_ids": ["EV-FAKE-999"]}, {})
    brief = _live_brief(_service(llm), frame, "market-chestnut")

    assert llm.calls == 2
    assert brief.source == "llm"
    assert (brief.frame_id, brief.corridor_id, brief.as_of) == (
        frame.frame_id,
        "market-chestnut",
        frame.as_of,
    )
    assert (brief.provider, brief.model) == ("test-provider", "test-model")
    allowed = {e.evidence_id for e in frame.evidence if e.corridor_id == "market-chestnut"}
    assert brief.evidence_ids and set(brief.evidence_ids) <= allowed


def _assert_template(brief: ShiftBrief, frame: CorridorFrame, corridor_id: str) -> None:
    assert brief.source == "template"
    assert (brief.provider, brief.model) == (None, None)
    assert brief == build_template_brief(frame, corridor_id)


def test_twice_invalid_output_falls_back_to_template(frame: CorridorFrame):
    llm = ScriptedLLM({"evidence_ids": ["EV-FAKE-999"]})
    svc = _service(llm)
    _assert_template(_live_brief(svc, frame, "broad"), frame, "broad")
    assert llm.calls == 2  # retries={"output": 1} exhausted
    assert svc.provider_calls == 1


def test_provider_503_falls_back_to_template(frame: CorridorFrame):
    llm = ScriptedLLM(ModelHTTPError(503, "test-model", body="overloaded"))
    _assert_template(_live_brief(_service(llm), frame, "all"), frame, "all")
    assert llm.calls == 1


def test_timeout_falls_back_to_template(frame: CorridorFrame):
    async def scenario() -> ShiftBrief:
        model_cancelled = asyncio.Event()

        async def wait_for_cancel() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                model_cancelled.set()
                raise

        llm = ScriptedLLM(before=wait_for_cancel)
        svc = _service(llm, llm_timeout_s=0.05)
        async with asyncio.timeout(5.0) as guard:
            brief = await svc.generate_brief(
                frame, "girard", request_mode="live", frame_origin="live"
            )
        assert not guard.expired()
        assert model_cancelled.is_set()
        assert llm.calls == 1
        return brief

    _assert_template(asyncio.run(scenario()), frame, "girard")


@pytest.mark.parametrize("word", CAUSAL_WORDS)
def test_causal_wording_is_retried_then_accepted(frame: CorridorFrame, word: str):
    llm = ScriptedLLM(
        {"summary": f"The dock drain was {word} the bus gap."},
        {"summary": "The dock drain is associated with the bus gap."},
    )
    brief = _live_brief(_service(llm), frame, "market-chestnut")
    assert llm.calls == 2
    assert brief.source == "llm"
    assert "associated with" in brief.summary


@pytest.mark.parametrize("word", CAUSAL_WORDS)
def test_persistent_causal_wording_falls_back_to_template(frame: CorridorFrame, word: str):
    llm = ScriptedLLM({"actions": [f"Rebalance; bikes left {word} the gap."]})
    _assert_template(_live_brief(_service(llm), frame, "all"), frame, "all")
    assert llm.calls == 2


@pytest.mark.parametrize("numeral", ["999", "47"])
def test_unverified_numerals_are_retried(frame: CorridorFrame, numeral: str):
    assert numeral not in verified_numerals(frame, "broad")
    retried = ScriptedLLM({"headline": f"{numeral} buses missing"}, {})
    brief = _live_brief(_service(retried), frame, "broad")
    assert (retried.calls, brief.source) == (2, "llm")

    stubborn = ScriptedLLM({"headline": f"{numeral} buses missing"})
    _assert_template(_live_brief(_service(stubborn), frame, "broad"), frame, "broad")
    assert stubborn.calls == 2


def test_verified_numerals_from_evidence_are_accepted(frame: CorridorFrame):
    late = next(e for e in frame.evidence if e.kind == "late")
    llm = ScriptedLLM(
        {"headline": f"Route {late.route_id} trip {late.trip_id} running 15 min late"}
    )
    brief = _live_brief(_service(llm), frame, late.corridor_id)
    assert (llm.calls, brief.source) == (1, "llm")


def test_template_brief_invariants(frame: CorridorFrame):
    corridors = [*frame.corridor_ids, "all"]
    for cid in corridors:
        brief = build_template_brief(frame, cid)
        assert brief == build_template_brief(frame, cid)  # deterministic
        allowed = [e for e in frame.evidence if cid == "all" or e.corridor_id == cid]
        assert brief.evidence_ids == [e.evidence_id for e in allowed]
        assert (brief.source, brief.provider, brief.model) == ("template", None, None)
        assert (brief.frame_id, brief.corridor_id, brief.as_of) == (
            frame.frame_id,
            cid,
            frame.as_of,
        )
        for text in (brief.headline, brief.summary, *brief.actions):
            assert "caus" not in text.lower() and "because" not in text.lower()
        assert validate_brief_grounding(brief, frame, cid) is brief

    linked = next(e for e in frame.evidence if e.kind == "coincident_pressure")
    brief = build_template_brief(frame, linked.corridor_id)
    assert "Bike availability fell during the same service gap" in brief.summary
    assert any("associated with" in a for a in brief.actions)

    quiet = frame.model_copy(
        update={"evidence": [e for e in frame.evidence if e.corridor_id != "girard"]}
    )
    for f, cid in ((quiet, "girard"), (frame.model_copy(update={"evidence": []}), "all")):
        brief = build_template_brief(f, cid)
        assert brief.evidence_ids == []
        assert "monitoring, no active evidence" in brief.headline
        assert brief.actions == ["Keep monitoring; the current feeds indicate no intervention."]
        validate_brief_grounding(brief, f, cid)


def test_build_model_swappable_providers_without_network():
    anthropic = build_model(
        Settings(llm_provider="anthropic", llm_model="claude-test", anthropic_api_key="k")
    )
    assert anthropic is not None
    assert isinstance(anthropic.model, AnthropicModel)
    assert (anthropic.provider, anthropic.model_name) == ("anthropic", "claude-test")

    openai = build_model(
        Settings(
            llm_provider="openai",
            llm_model="gpt-test",
            openai_api_key="k",
            llm_base_url="http://localhost:9999/v1",
        )
    )
    assert openai is not None
    assert isinstance(openai.model, OpenAIChatModel)
    assert (openai.provider, openai.model_name) == ("openai", "gpt-test")
    assert openai.model.base_url.rstrip("/") == "http://localhost:9999/v1"

    for missing in (
        Settings(llm_provider="anthropic", llm_model="claude-test"),
        Settings(llm_provider="openai", llm_model="gpt-test"),
        Settings(llm_model="claude-test", anthropic_api_key="k"),
        Settings(llm_provider="anthropic", anthropic_api_key="k"),
        Settings(llm_provider="mystery", llm_model="m", anthropic_api_key="k"),
    ):
        assert build_model(missing) is None


def test_unconfigured_provider_returns_template_with_zero_calls(frame: CorridorFrame):
    svc = _service(None, llm_provider="anthropic", llm_model="claude-test")
    assert not svc.llm_configured
    _assert_template(_live_brief(svc, frame, "all"), frame, "all")
    assert svc.provider_calls == 0


# --- 2. Per-request policy truth table ---------------------------------------------------------


def test_policy_truth_table_unit():
    ev = CopilotService.evaluate_policy
    assert ev("replay", "replay", "replay", False) == "template"
    assert ev("replay", "replay", "replay", True) == "llm_replay"
    assert ev("live", "replay", "replay", False) == "template"
    assert ev("live", "replay", "replay", True) == "llm_replay"
    assert ev("live", "live", "live", False) == "llm_live"
    for allow in (False, True):
        with pytest.raises(LiveModeDisabledError):
            ev("replay", "live", "live", allow)


def test_replay_without_ai_is_template_and_startup_guard_blocks_requests(
    tiny_fixtures: Path, tiny_frames: list[CorridorFrame], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    llm = ScriptedLLM()
    app = _replay_app(tiny_fixtures, llm)
    with TestClient(app) as client:
        assert models.ALLOW_MODEL_REQUESTS is False  # set once at startup
        for f in tiny_frames:
            resp = client.post("/api/brief", json=_brief_body(f, "replay", "market-chestnut"))
            assert resp.status_code == 200
            assert resp.json() == build_template_brief(f, "market-chestnut").model_dump(mode="json")
    assert (llm.calls, runtime_of(app).copilot.provider_calls) == (0, 0)

    # The guard never flips False back to True.
    apply_startup_model_guard(Settings(mode="live"))
    apply_startup_model_guard(Settings(mode="replay", allow_replay_ai=True))
    assert models.ALLOW_MODEL_REQUESTS is False


def test_startup_guard_leaves_flag_alone_when_ai_is_allowed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    apply_startup_model_guard(Settings(mode="replay", allow_replay_ai=True))
    apply_startup_model_guard(Settings(mode="live"))
    assert models.ALLOW_MODEL_REQUESTS is True
    apply_startup_model_guard(Settings(mode="replay"))
    assert models.ALLOW_MODEL_REQUESTS is False


def test_replay_with_ai_calls_llm_once_then_caches(tiny_fixtures: Path, frame: CorridorFrame):
    llm = ScriptedLLM()
    app = _replay_app(tiny_fixtures, llm, allow_replay_ai=True)
    with TestClient(app) as client:
        body = {**_brief_body(frame, "replay", "broad"), "recording_id": TINY_ID}
        first = client.post("/api/brief", json=body)
        second = client.post("/api/brief", json=body)
    assert first.status_code == second.status_code == 200
    assert first.json()["source"] == "llm"
    assert first.json() == second.json()
    assert (llm.calls, runtime_of(app).copilot.provider_calls) == (1, 1)


@pytest.mark.parametrize("allow", [False, True])
def test_replay_server_rejects_live_briefs(tiny_fixtures: Path, frame: CorridorFrame, allow: bool):
    llm = ScriptedLLM()
    with TestClient(_replay_app(tiny_fixtures, llm, allow_replay_ai=allow)) as client:
        resp = client.post("/api/brief", json=_brief_body(frame, "live"))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "live_mode_disabled"
    assert llm.calls == 0


def test_live_server_concurrent_live_llm_and_replay_templates(
    tiny_fixtures: Path, tiny_frames: list[CorridorFrame], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    gate, entered = asyncio.Event(), asyncio.Event()

    async def pause() -> None:
        entered.set()
        await gate.wait()

    llm = ScriptedLLM(before=pause)
    clock = Clock(LIVE_T0)
    app = _live_app(tiny_fixtures, tiny_fixtures, clock, llm, llm_timeout_s=5.0)
    rt = runtime_of(app)

    async def scenario() -> None:
        async with serving(app), client_for(app) as client:
            live_frame = await _tick(app, clock)
            live = asyncio.create_task(
                client.post("/api/brief", json=_brief_body(live_frame, "live"))
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            replays = await asyncio.gather(
                *(
                    client.post("/api/brief", json=_brief_body(f, "replay", cid))
                    for f in tiny_frames
                    for cid in ("all", *f.corridor_ids)
                )
            )
            assert not live.done()  # every replay finished while the live call was paused
            assert all(r.status_code == 200 for r in replays)
            assert {r.json()["source"] for r in replays} == {"template"}
            assert rt.copilot.provider_calls == 1 and llm.calls == 1
            assert models.ALLOW_MODEL_REQUESTS is True
            gate.set()
            resp = await live
            assert resp.status_code == 200
            assert resp.json()["source"] == "llm"
            assert resp.json()["frame_id"] == live_frame.frame_id

    asyncio.run(scenario())
    assert (rt.copilot.provider_calls, llm.calls) == (1, 1)
    assert llm.allow_flags == [True]
    assert models.ALLOW_MODEL_REQUESTS is True


def test_live_server_replay_with_ai_calls_llm_and_caches(tiny_fixtures: Path, frame: CorridorFrame):
    llm = ScriptedLLM()
    clock = Clock(LIVE_T0)
    app = _live_app(tiny_fixtures, tiny_fixtures, clock, llm, allow_replay_ai=True)

    async def scenario() -> list[httpx.Response]:
        async with serving(app), client_for(app) as client:
            body = _brief_body(frame, "replay", "girard")
            return [await client.post("/api/brief", json=body) for _ in range(3)]

    responses = asyncio.run(scenario())
    assert {r.json()["source"] for r in responses} == {"llm"}
    assert responses[0].json() == responses[2].json()
    assert (llm.calls, runtime_of(app).copilot.provider_calls) == (1, 1)


def test_live_briefs_rate_limited_per_ip_and_window(empty_fixtures: Path, tiny_fixtures: Path):
    llm = ScriptedLLM()
    clock = Clock(LIVE_T0)
    app = _live_app(
        empty_fixtures, tiny_fixtures, clock, llm, brief_rate_limit_per_ip=2, brief_rate_window_s=60
    )

    async def scenario() -> None:
        async with serving(app), client_for(app, "10.0.0.1") as a, client_for(app, "10.0.0.2") as b:
            body = _brief_body(await _tick(app, clock), "live")

            async def source(c: httpx.AsyncClient) -> str:
                resp = await c.post("/api/brief", json=body)
                assert resp.status_code == 200
                return resp.json()["source"]

            assert [await source(a) for _ in range(3)] == ["llm", "llm", "template"]
            assert llm.calls == 2
            assert await source(b) == "llm"  # another IP is still admitted
            assert llm.calls == 3
            clock.t += 61  # the first IP's window has slid past both hits
            assert await source(a) == "llm"
            assert llm.calls == 4

    asyncio.run(scenario())
    assert runtime_of(app).copilot.provider_calls == 4


def test_live_briefs_global_daily_cap_resets_next_utc_day(
    empty_fixtures: Path, tiny_fixtures: Path
):
    llm = ScriptedLLM()
    clock = Clock(LIVE_T0)
    app = _live_app(empty_fixtures, tiny_fixtures, clock, llm, brief_daily_cap=3)

    async def scenario() -> None:
        async with serving(app):
            body = _brief_body(await _tick(app, clock), "live")
            sources = []
            for i in range(4):
                async with client_for(app, f"10.0.1.{i}") as c:
                    sources.append((await c.post("/api/brief", json=body)).json()["source"])
            assert sources == ["llm", "llm", "llm", "template"]
            assert llm.calls == 3
            clock.t += 86_400
            async with client_for(app, "10.0.1.9") as c:
                assert (await c.post("/api/brief", json=body)).json()["source"] == "llm"
            assert llm.calls == 4

    asyncio.run(scenario())


def test_brief_410_for_unknown_or_mismatched_frames_and_404_for_unknown_corridor(
    tiny_fixtures: Path, frame: CorridorFrame
):
    with TestClient(_replay_app(tiny_fixtures)) as client:
        for body in (
            {"mode": "replay", "frame_id": "tiny-phl:1", "corridor_id": "all"},
            {**_brief_body(frame, "replay"), "recording_id": "other-recording"},
        ):
            resp = client.post("/api/brief", json=body)
            assert resp.status_code == 410
            assert resp.json()["detail"]["code"] == "frame_expired"
        resp = client.post("/api/brief", json=_brief_body(frame, "replay", "nowhere"))
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "unknown_corridor"
        ok = client.post(
            "/api/brief", json={**_brief_body(frame, "replay"), "recording_id": TINY_ID}
        )
        assert ok.status_code == 200


# --- 3. HTTP endpoints, non-blocking health, replay DB closure ---------------------------------


def test_health_stays_responsive_while_db_worker_blocked_and_feed_times_out(
    empty_fixtures: Path, tiny_fixtures: Path
):
    clock = Clock(LIVE_T0)
    app = _live_app(empty_fixtures, tiny_fixtures, clock)
    started, release = threading.Event(), threading.Event()

    def blocking_job(con: duckdb.DuckDBPyConnection) -> int:
        started.set()
        release.wait(timeout=10)
        row = con.execute("SELECT 42").fetchone()
        return int(row[0]) if row else -1

    async def hang(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200)

    async def scenario() -> None:
        async with serving(app), client_for(app) as client:
            db = runtime_of(app).live_db
            assert db is not None
            job = asyncio.create_task(db.run(blocking_job))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                t0 = time.perf_counter()
                async with httpx.AsyncClient(transport=httpx.MockTransport(hang)) as feeds:
                    health, outcome = await asyncio.gather(
                        client.get("/api/health"),
                        fetch_feed(feeds, "vehicles", "http://feeds.test/v.pb", timeout_s=0.05),
                    )
                assert time.perf_counter() - t0 < 1.0
                assert health.status_code == 200
                assert HealthResponse.model_validate(health.json()).mode == "live"
                assert (outcome.ok, outcome.error_code) == (False, "timeout")
                assert not job.done()  # the DB worker was still held the whole time
            finally:
                release.set()
            assert await job == 42

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_temporary_replay_duckdb_is_closed_after_startup(
    tiny_fixtures: Path, monkeypatch: pytest.MonkeyPatch
):
    captured: list[duckdb.DuckDBPyConnection] = []
    real_open = replay_export.open_connection

    def spy(**kwargs: Any) -> duckdb.DuckDBPyConnection:
        con = real_open(**kwargs)
        captured.append(con)
        return con

    monkeypatch.setattr(replay_export, "open_connection", spy)
    app = _replay_app(tiny_fixtures)
    with TestClient(app):
        rt = runtime_of(app)
        assert rt.replay_db_closed is True
        assert len(rt.replay_frames) == len(TINY_TICKS)
        assert len(captured) == 1
        with pytest.raises(duckdb.ConnectionException):
            captured[0].execute("SELECT 1")


def _replace_station_names(recording: Path, name: str) -> None:
    with open_connection() as con:
        load_tables_from_parquet(con, recording, ("station_information",))
        con.execute("UPDATE station_information SET name = ?", [name])
        export_tables_to_parquet(con, recording, ("station_information",))


def test_startup_bundle_is_deterministic_and_keeps_recordings_separate(
    tiny_fixtures: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixtures = tmp_path / "fixtures"
    shutil.copytree(tiny_fixtures, fixtures)
    other_id = "second-phl"
    other = shutil.copytree(fixtures / TINY_ID, fixtures / "other-directory")
    manifest_path = other / "manifest.json"
    manifest = RecordingManifest.model_validate_json(manifest_path.read_bytes())
    second_manifest = manifest.model_copy(update={"recording_id": other_id})
    manifest_path.write_text(second_manifest.model_dump_json())
    _replace_station_names(other, "Second recording station")

    path = tmp_path / "startup.json"
    monkeypatch.setattr(replay_export, "STARTUP_BUNDLE_PATH", path)
    replay_export.export_startup_bundle(fixtures, path)
    original = path.read_bytes()
    replay_export.export_startup_bundle(fixtures, path)
    assert path.read_bytes() == original

    fixtures = fixtures.rename(tmp_path / "moved-fixtures")
    recordings = replay_export.load_startup_bundle(fixtures)
    assert recordings is not None
    assert {rec.manifest.recording_id: rec.fixture_dir for rec in recordings} == {
        TINY_ID: fixtures / TINY_ID,
        other_id: fixtures / other.name,
    }

    def unexpected_connection(**_: Any) -> None:
        pytest.fail("valid startup bundle opened a replay database")

    monkeypatch.setattr(replay_export, "open_connection", unexpected_connection)
    with TestClient(_replay_app(fixtures, default_recording_id=other_id)) as client:
        index = RecordingsIndex.model_validate(client.get("/api/recordings").json())
        assert index.default_recording_id == other_id
        assert [recording.recording_id for recording in index.recordings] == [other_id, TINY_ID]
        static = StaticPayload.model_validate(client.get("/api/static").json())
        assert {station.name for station in static.stations} == {"Second recording station"}
        for recording in index.recordings:
            manifest = RecordingManifest.model_validate(client.get(recording.manifest_url).json())
            assert [tick.tick_closed_at for tick in manifest.ticks] == TINY_TICKS
            for tick in manifest.ticks:
                assert tick.frame_url is not None
                frame = CorridorFrame.model_validate(client.get(tick.frame_url).json())
                assert frame.recording_id == recording.recording_id
                assert frame.frame_id == f"{recording.recording_id}:{tick.tick_closed_at}"

    with TestClient(_live_app(fixtures, fixtures, Clock(LIVE_T0))) as client:
        assert client.get(f"/api/replay/{TINY_ID}/state?asOf={TINY_TICKS[-1]}").status_code == 200
        assert client.get("/api/state").status_code == 404
        health = HealthResponse.model_validate(client.get("/api/health").json())
        assert health.ring_buffer_size == 0
        assert not health.core_ready and not health.linkage_ready


@pytest.mark.parametrize("change", ["manifest", "parquet", "corrupt bundle"])
def test_startup_bundle_falls_back_to_current_fixtures(
    tiny_fixtures: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
):
    fixtures = shutil.copytree(tiny_fixtures, tmp_path / "fixtures")
    path = tmp_path / "startup.json"
    monkeypatch.setattr(replay_export, "STARTUP_BUNDLE_PATH", path)
    replay_export.export_startup_bundle(fixtures, path)
    if change == "manifest":
        manifest = fixtures / TINY_ID / "manifest.json"
        manifest.write_bytes(manifest.read_bytes().replace(b"Tiny PHL", b"New  PHL"))
    elif change == "parquet":
        _replace_station_names(fixtures / TINY_ID, "Updated station")
    else:
        path.write_text("{")

    with TestClient(_replay_app(fixtures)) as client:
        assert replay_export.load_startup_bundle(fixtures) is None
        assert client.get(f"/api/replay/{TINY_ID}/state?asOf={TINY_TICKS[-1]}").status_code == 200
        if change == "manifest":
            assert client.get(f"/api/replay/{TINY_ID}/manifest").json()["label"] == "New  PHL"
        elif change == "parquet":
            static = StaticPayload.model_validate(client.get("/api/static").json())
            assert {station.name for station in static.stations} == {"Updated station"}


def test_replay_http_endpoints(tiny_fixtures: Path, tiny_frames: list[CorridorFrame]):
    with TestClient(_replay_app(tiny_fixtures)) as client:
        index = RecordingsIndex.model_validate(client.get("/api/recordings").json())
        assert index.default_recording_id == TINY_ID
        assert [r.manifest_url for r in index.recordings] == [f"/api/replay/{TINY_ID}/manifest"]

        static = client.get("/api/static")
        assert static.status_code == 200
        assert set(static.json()) == set(StaticPayload.model_fields)
        StaticPayload.model_validate(static.json())

        manifest = RecordingManifest.model_validate(
            client.get(f"/api/replay/{TINY_ID}/manifest").json()
        )
        assert manifest.static_url == f"/api/replay/{TINY_ID}/static"
        assert client.get(manifest.static_url).json() == static.json()
        assert [t.tick_closed_at for t in manifest.ticks] == TINY_TICKS
        for tick, f in zip(manifest.ticks, tiny_frames, strict=True):
            assert tick.frame_id == f.frame_id
            assert tick.frame_url == f"/api/replay/{TINY_ID}/state?asOf={tick.tick_closed_at}"
            resp = client.get(tick.frame_url)
            assert resp.status_code == 200
            assert CorridorFrame.model_validate(resp.json()) == f

        for url in (
            "/api/replay/nope/manifest",
            "/api/replay/nope/static",
            "/api/replay/nope/state?asOf=1",
            f"/api/replay/{TINY_ID}/state?asOf=12345",
        ):
            resp = client.get(url)
            assert resp.status_code == 404, url

        assert client.get("/api/state").status_code == 404  # no live state in replay mode
        health = HealthResponse.model_validate(client.get("/api/health").json())
        assert (health.mode, health.ring_buffer_size) == ("replay", 0)
        assert health.core_ready == tiny_frames[-1].core_ready
        assert health.live is None


def test_live_startup_serves_before_static_bootstrap_finishes(
    tiny_fixtures: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    started, cancelled = threading.Event(), threading.Event()

    async def pending_initializer(*_: Any) -> None:
        started.set()
        try:
            await asyncio.Event().wait()  # a SEPTA download that never finishes
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(app_main, "default_static_initializer", pending_initializer)
    clock = Clock(LIVE_T0)
    shutil.copytree(tiny_fixtures / TINY_ID, tmp_path / "different-directory-name")
    settings = Settings(mode="live", fixtures_dir=tmp_path, default_recording_id="missing")
    app = create_app(settings, fetchers=_failing_fetchers(clock), clock=clock)
    with TestClient(app) as client:
        assert started.wait(5)
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["live"]["poller_status"] == "starting"
        assert health.json()["live"]["ready"] is False
        static = client.get("/api/static")
        assert static.status_code == 200  # seeded from the resolved default fixture
        assert StaticPayload.model_validate(static.json()).stops
        deadline = time.monotonic() + 5
        while (state := client.get("/api/state")).status_code == 404:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert state.json()["frame_id"] == f"live:{LIVE_T0}"
    assert cancelled.is_set()


def test_live_server_serves_static_geometry_per_replay_recording(
    tiny_fixtures: Path, tmp_path: Path
):
    shutil.copytree(tiny_fixtures / TINY_ID, tmp_path / TINY_ID)
    other = tmp_path / "other"
    with open_connection() as con:
        load_tables_from_parquet(con, tmp_path / TINY_ID)
        con.execute("UPDATE station_information SET name = 'Other recording station'")
        export_tables_to_parquet(con, other)
    manifest = RecordingManifest.model_validate_json(
        (tmp_path / TINY_ID / "manifest.json").read_text()
    ).model_copy(update={"recording_id": "other"})
    (other / "manifest.json").write_text(manifest.model_dump_json())

    app = _live_app(tmp_path, tiny_fixtures, Clock(LIVE_T0))
    with TestClient(app) as client:
        live = client.get("/api/static").json()
        other_static_url = client.get("/api/replay/other/manifest").json()["static_url"]
        other_payload = StaticPayload.model_validate(client.get(other_static_url).json())
        assert client.get(f"/api/replay/{TINY_ID}/static").json() == live
        assert {station.name for station in other_payload.stations} == {"Other recording station"}
        assert all(station["name"] != "Other recording station" for station in live["stations"])


def test_live_state_etag_and_304(empty_fixtures: Path, tiny_fixtures: Path):
    clock = Clock(LIVE_T0)
    app = _live_app(empty_fixtures, tiny_fixtures, clock)

    async def scenario() -> None:
        async with serving(app), client_for(app) as client:
            missing = await client.get("/api/state")
            assert missing.status_code == 404
            assert missing.json()["detail"]["code"] == "no_live_frame"
            static = await client.get("/api/static")
            assert static.status_code == 200 and set(static.json()) == set(
                StaticPayload.model_fields
            )

            first = await _tick(app, clock)
            resp = await client.get("/api/state")
            etag = resp.headers["etag"]
            assert resp.status_code == 200 and etag == f'"{first.frame_id}"'
            assert CorridorFrame.model_validate(resp.json()) == first

            cached = await client.get("/api/state", headers={"If-None-Match": etag})
            assert cached.status_code == 304 and cached.headers["etag"] == etag

            second = await _tick(app, clock)
            fresh = await client.get("/api/state", headers={"If-None-Match": etag})
            assert fresh.status_code == 200
            assert fresh.headers["etag"] == f'"{second.frame_id}"' != etag

    asyncio.run(scenario())


async def _live_health(client: httpx.AsyncClient) -> LiveHealth:
    response = await client.get("/api/health")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    health = HealthResponse.model_validate(response.json())
    assert health.status == "ok" and health.live is not None
    return health.live


def test_live_health_ages_between_ticks_and_recovers(
    empty_fixtures: Path, tiny_fixtures: Path, monkeypatch: pytest.MonkeyPatch
):
    clock = Clock(LIVE_T0)
    app = _live_app(empty_fixtures, tiny_fixtures, clock, poll_interval_s=30, feed_timeout_s=5)
    tick = poller_module.run_tick

    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_tick(*args: Any, **kwargs: Any) -> TickResult:
        entered.set()
        await release.wait()
        return await tick(*args, **kwargs)

    async def scenario() -> None:
        async with serving(app), client_for(app) as client:
            initial = await _live_health(client)
            assert (initial.poller_status, initial.frame_status, initial.ready) == (
                "starting",
                "waiting",
                False,
            )
            assert initial.last_attempt_at is initial.last_success_at is initial.frame_age_s is None
            assert initial.stale_after_s == 65
            clock.t += 65
            stalled = await _live_health(client)
            assert (stalled.poller_status, stalled.frame_status, stalled.ready) == (
                "stalled",
                "waiting",
                False,
            )

            first = await _tick(app, clock)
            # A published frame can contain degraded upstream feeds while the poller is healthy.
            assert all(feed.status == "degraded" for feed in first.feed_health.values())
            clock.t = first.as_of + 64
            fresh = await _live_health(client)
            assert (fresh.poller_status, fresh.frame_status, fresh.ready) == (
                "healthy",
                "fresh",
                True,
            )
            assert (
                fresh.last_attempt_at == fresh.last_success_at == fresh.frame_as_of == first.as_of
            )
            assert fresh.frame_age_s == 64

            poller = runtime_of(app).poller
            assert poller is not None
            monkeypatch.setattr(poller_module, "run_tick", delayed_tick)
            pending = asyncio.create_task(poller.poll_once())
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                clock.t += 1
                stale = await _live_health(client)
                assert (stale.poller_status, stale.frame_status, stale.ready) == (
                    "stalled",
                    "stale",
                    False,
                )
                assert stale.frame_age_s == 65 and stale.last_attempt_at == clock.t - 1
                cached_headers = {"If-None-Match": f'"{first.frame_id}"'}
                assert (await client.get("/api/state", headers=cached_headers)).status_code == 304
            finally:
                release.set()
                second = await pending
            assert second is not None
            recovered = await _live_health(client)
            assert recovered.ready and recovered.frame_as_of == second.as_of
            assert recovered.last_success_at == second.as_of and recovered.consecutive_failures == 0
            state = await client.get("/api/state", headers=cached_headers)
            assert state.status_code == 200 and state.json()["frame_id"] == second.frame_id

            await poller.stop()
            stopped = await _live_health(client)
            assert (stopped.poller_status, stopped.frame_status, stopped.ready) == (
                "stopped",
                "fresh",
                False,
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("has_frame", [False, True])
def test_live_health_counts_poll_errors_until_publication(
    empty_fixtures: Path, tiny_fixtures: Path, monkeypatch: pytest.MonkeyPatch, has_frame: bool
):
    clock = Clock(LIVE_T0)
    app = _live_app(empty_fixtures, tiny_fixtures, clock)

    def fail_detection(*_args: Any, **_kwargs: Any) -> CorridorFrame:
        raise RuntimeError("test detector failure")

    async def scenario() -> None:
        async with serving(app), client_for(app) as client:
            first = await _tick(app, clock) if has_frame else None
            poller = runtime_of(app).poller
            assert poller is not None
            with monkeypatch.context() as patch:
                patch.setattr(poller_module, "compute_frame", fail_detection)
                for attempt in (1, 2):
                    with pytest.raises(RuntimeError, match="test detector failure"):
                        await poller.poll_once()
                    health = await _live_health(client)
                    assert health.consecutive_failures == attempt
                    assert health.last_attempt_at == clock.t
                    assert health.last_success_at == (first.as_of if first else None)
                    if attempt == 1:
                        assert health.poller_status == ("healthy" if has_frame else "starting")
                    clock.t += 60

            assert health.poller_status == "failing" and not health.ready
            assert health.frame_status == ("fresh" if has_frame else "waiting")
            state = await client.get("/api/state")
            if first is None:
                assert state.status_code == 404
            else:
                assert state.json()["frame_id"] == first.frame_id

            frame = await poller.poll_once()
            assert frame is not None
            recovered = await _live_health(client)
            assert recovered.poller_status == "healthy" and recovered.ready
            assert recovered.consecutive_failures == 0 and recovered.last_success_at == frame.as_of

    asyncio.run(scenario())


# --- 4. Poller single-flight, ring buffer, history pruning -------------------------------------


def test_poller_is_single_flight(tiny_fixtures: Path):
    clock = Clock(LIVE_T0)
    gate, entered = asyncio.Event(), asyncio.Event()
    calls: dict[str, int] = dict.fromkeys(FEED_ORDER, 0)
    failing = _failing_fetchers(clock)

    def paused(feed: FeedName) -> FeedFetcher:
        async def fetch() -> FeedFetchOutcome:
            calls[feed] += 1
            entered.set()
            await gate.wait()
            return await failing[feed]()

        return fetch

    async def scenario(db: DatabaseWorker) -> None:
        await _static_from(tiny_fixtures)(db)
        poller = LivePoller(
            db, Settings(mode="live"), fetchers={f: paused(f) for f in FEED_ORDER}, clock=clock
        )
        first = asyncio.create_task(poller.poll_once())
        await asyncio.wait_for(entered.wait(), timeout=2)
        t0 = time.perf_counter()
        assert await poller.poll_once() is None
        assert time.perf_counter() - t0 < 0.1
        gate.set()
        frame = await first
        assert frame is not None and frame.frame_id == f"live:{LIVE_T0}"
        assert calls == dict.fromkeys(FEED_ORDER, 1)
        assert poller.ring_buffer.frame_ids() == [frame.frame_id]

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))


def test_ring_buffer_keeps_newest_ten_frames(empty_fixtures: Path, tiny_fixtures: Path):
    clock = Clock(LIVE_T0)
    app = _live_app(empty_fixtures, tiny_fixtures, clock, live_ring_buffer_size=10)
    rt = runtime_of(app)

    async def scenario() -> None:
        async with serving(app), client_for(app) as client:
            frames = [await _tick(app, clock) for _ in range(12)]
            assert len(rt.ring_buffer) == 10
            assert rt.ring_buffer.frame_ids() == [f.frame_id for f in frames[2:]]
            health = (await client.get("/api/health")).json()
            assert health["ring_buffer_size"] == 10
            for f in frames[:2]:
                resp = await client.post("/api/brief", json=_brief_body(f, "live"))
                assert resp.status_code == 410
                assert resp.json()["detail"]["code"] == "frame_expired"
            for f in frames[2:]:
                resp = await client.post("/api/brief", json=_brief_body(f, "live"))
                assert resp.status_code == 200
                assert resp.json()["frame_id"] == f.frame_id

    asyncio.run(scenario())


def _insert_history(con: duckdb.DuckDBPyConnection, tag: str, ts: int) -> None:
    tick, poll = f"t-{tag}", f"t-{tag}:vehicles"
    con.execute("INSERT INTO ticks VALUES (?, ?)", [tick, ts])
    con.execute(
        "INSERT INTO polls (poll_id, tick_id, feed, started_at, completed_at, ok, entity_count) "
        "VALUES (?, ?, 'vehicles', ?, ?, true, 0)",
        [poll, tick, ts, ts],
    )
    base = [tick, poll, ts]
    con.execute(
        "INSERT INTO vehicle_positions (tick_id, poll_id, received_at, vehicle_id) "
        "VALUES (?, ?, ?, 'veh')",
        base,
    )
    con.execute(
        "INSERT INTO trip_updates (tick_id, poll_id, received_at, trip_id, schedule_relationship)"
        " VALUES (?, ?, ?, 'trip', 'SCHEDULED')",
        base,
    )
    con.execute(
        "INSERT INTO stop_time_updates "
        "(tick_id, poll_id, received_at, trip_id, stop_id, schedule_relationship) "
        "VALUES (?, ?, ?, 'trip', 'stop', 'SCHEDULED')",
        base,
    )
    con.execute(
        "INSERT INTO station_status VALUES (?, ?, ?, 'st', 1, 1, 1, 0, true, true, true, ?)",
        [*base, ts],
    )


HISTORY_TABLES = (
    "ticks",
    "polls",
    "vehicle_positions",
    "trip_updates",
    "stop_time_updates",
    "station_status",
)


def _history_counts(con: duckdb.DuckDBPyConnection, tag: str) -> dict[str, int]:
    out = {}
    for table in HISTORY_TABLES:
        row = con.execute(
            f"SELECT count(*) FROM {table} WHERE tick_id = ?", [f"t-{tag}"]
        ).fetchone()
        out[table] = int(row[0]) if row else 0
    return out


def test_prune_live_history_deletes_only_old_rows():
    con = open_connection(threads=1)
    try:
        _insert_history(con, "old", 1_000)
        _insert_history(con, "new", 5_000)
        assert prune_live_history(con, cutoff_epoch=4_000) == len(HISTORY_TABLES)
        assert _history_counts(con, "old") == dict.fromkeys(HISTORY_TABLES, 0)
        assert _history_counts(con, "new") == dict.fromkeys(HISTORY_TABLES, 1)
    finally:
        con.close()


def test_poll_once_prunes_history_beyond_retention(tiny_fixtures: Path):
    clock = Clock(LIVE_T0)
    retention = 150

    async def scenario(db: DatabaseWorker) -> None:
        await _static_from(tiny_fixtures)(db)
        await db.run(lambda con: _insert_history(con, "old", LIVE_T0 - 1_000))
        poller = LivePoller(
            db,
            replace(Settings(mode="live"), live_history_retention_s=retention),
            fetchers=_failing_fetchers(clock),
            clock=clock,
        )
        published = []
        for _ in range(5):
            frame = await poller.poll_once()
            assert frame is not None
            published.append(frame.as_of)
            clock.t += 60
        await db.run(lambda con: _insert_history(con, "fresh", published[-1]))
        last = published[-1]

        def snapshot(con: duckdb.DuckDBPyConnection) -> tuple[list[int], list[int], dict]:
            real = "WHERE tick_id NOT LIKE 't-%' ORDER BY 1"  # skip the hand-inserted rows
            ticks = [
                r[0] for r in con.execute(f"SELECT tick_closed_at FROM ticks {real}").fetchall()
            ]
            polls = [
                r[0]
                for r in con.execute(f"SELECT DISTINCT completed_at FROM polls {real}").fetchall()
            ]
            return ticks, polls, _history_counts(con, "old")

        ticks, polls, old = await db.run(snapshot)
        assert old == dict.fromkeys(HISTORY_TABLES, 0)
        assert ticks == [t for t in published if t >= last - retention]
        assert min(ticks) < last  # recent rows survive
        assert polls == ticks
        fresh = await db.run(lambda con: _history_counts(con, "fresh"))
        assert fresh == dict.fromkeys(HISTORY_TABLES, 1)

    with DatabaseWorker() as db:
        asyncio.run(scenario(db))


# --- 5. Static export parity on the real fixture -----------------------------------------------


@pytest.fixture(scope="module")
def exported(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, RecordingsIndex]:
    out = tmp_path_factory.mktemp("export") / "demo"
    index = export_replay_bundle(REAL_FIXTURES_DIR, out, default_recording_id=REAL_ID)
    return out, index


@pytest.fixture(scope="module")
def canonical_real() -> tuple[StaticPayload, dict[int, CorridorFrame]]:
    """An independent single-thread DuckDB computing the expected payloads."""
    con = open_connection(threads=1)
    try:
        load_tables_from_parquet(con, REAL_FIXTURES_DIR / REAL_ID)
        static = build_static_payload(con)
        frames = {
            t.tick_closed_at: compute_frame(con, t.tick_closed_at, recording_id=REAL_ID)
            for t in REAL_MANIFEST.ticks
        }
    finally:
        con.close()
    return static, frames


@pytest.fixture(scope="module")
def real_replay_client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    startup_path = tmp_path_factory.mktemp("startup") / "replay.json"
    replay_export.export_startup_bundle(REAL_FIXTURES_DIR, startup_path)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(models, "ALLOW_MODEL_REQUESTS", models.ALLOW_MODEL_REQUESTS)
        mp.setattr(replay_export, "STARTUP_BUNDLE_PATH", startup_path)
        app = create_app(Settings(mode="replay", fixtures_dir=REAL_FIXTURES_DIR))
        with TestClient(app) as client:
            yield client


def test_export_paths_and_urls_are_colon_free(exported: tuple[Path, RecordingsIndex]):
    out, index = exported
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert files and all(":" not in f for f in files)

    index_json = json.loads((out / "index.json").read_text())
    assert index_json == index.model_dump(mode="json")
    assert index_json["default_recording_id"] == REAL_ID
    assert {OBSERVED_ID, REAL_ID} <= {r.recording_id for r in index.recordings}

    urls = []
    for recording in index.recordings:
        rec_id = recording.recording_id
        assert recording.manifest_url == f"/demo/{rec_id}/manifest.json"
        manifest = RecordingManifest.model_validate_json((out / rec_id / "manifest.json").read_text())
        assert manifest.recording_id == rec_id
        assert manifest.static_url is not None
        urls.extend([recording.manifest_url, manifest.static_url])
        for tick in manifest.ticks:
            assert tick.frame_url is not None
            urls.append(tick.frame_url)
            urls.extend(tick.brief_urls.values())
    assert all(u.startswith("/demo/") and ":" not in u for u in urls)
    expected = {"index.json", *(u.removeprefix("/demo/") for u in urls)}
    assert set(files) == expected  # every URL resolves to a file, and nothing else is written


def test_export_is_byte_identical_to_independent_computation(
    exported: tuple[Path, RecordingsIndex],
    canonical_real: tuple[StaticPayload, dict[int, CorridorFrame]],
):
    out, _ = exported
    rec = out / REAL_ID
    static, frames = canonical_real
    assert (rec / "static.json").read_text() == canonical(static)
    manifest = RecordingManifest.model_validate_json((rec / "manifest.json").read_text())
    assert [t.tick_closed_at for t in manifest.ticks] == list(frames)
    for tick in manifest.ticks:
        t, frame = tick.tick_closed_at, frames[tick.tick_closed_at]
        assert tick.frame_id == frame.frame_id
        assert (rec / "frames" / f"{t}.json").read_text() == canonical(frame)
        assert sorted(tick.brief_urls) == sorted(frame.corridor_ids)
        for cid in frame.corridor_ids:
            brief_text = (rec / "briefs" / str(t) / f"{cid}.json").read_text()
            assert brief_text == canonical(build_template_brief(frame, cid))


@pytest.mark.parametrize("recording_id", [REAL_ID, OBSERVED_ID])
def test_replay_api_matches_static_export(
    exported: tuple[Path, RecordingsIndex], real_replay_client: TestClient, recording_id: str
):
    out, _ = exported
    rec = out / recording_id
    client = real_replay_client
    assert client.get("/api/recordings").json()["default_recording_id"] == REAL_ID
    api_manifest = RecordingManifest.model_validate(
        client.get(f"/api/replay/{recording_id}/manifest").json()
    )
    assert api_manifest.static_url is not None
    assert canonical(client.get(api_manifest.static_url).json()) == (rec / "static.json").read_text()
    manifest = RecordingManifest.model_validate_json((rec / "manifest.json").read_text())
    assert api_manifest.label == manifest.label
    for tick in manifest.ticks:
        t = tick.tick_closed_at
        resp = client.get(f"/api/replay/{recording_id}/state", params={"asOf": t})
        assert canonical(resp.json()) == (rec / "frames" / f"{t}.json").read_text()
        for cid in tick.brief_urls:
            body = {"mode": "replay", "frame_id": tick.frame_id, "corridor_id": cid}
            brief = client.post("/api/brief", json={**body, "recording_id": recording_id})
            assert brief.status_code == 200
            assert canonical(brief.json()) == (rec / "briefs" / str(t) / f"{cid}.json").read_text()


def test_replay_export_cli(tiny_fixtures: Path, tmp_path: Path):
    out = tmp_path / "cli-demo"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.replay_export",
            "--out",
            str(out),
            "--fixtures-dir",
            str(tiny_fixtures),
            "--default-recording-id",
            TINY_ID,
        ],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "exported 1 recording(s)" in proc.stdout

    reference = tmp_path / "in-process"
    export_replay_bundle(tiny_fixtures, reference, default_recording_id=TINY_ID)
    cli_files = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
    ref_files = {
        p.relative_to(reference): p.read_bytes() for p in reference.rglob("*") if p.is_file()
    }
    assert cli_files == ref_files
    assert all(":" not in p.as_posix() for p in cli_files)
