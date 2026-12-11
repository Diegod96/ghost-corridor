"""Exercise the real SDK adapters with an in-process HTTP transport. No live calls."""

import asyncio
import json
from contextlib import closing

import httpx2
import pytest
from pydantic_ai import models

from app import main as app_main
from app.config import Settings
from app.copilot_smoke import (
    AS_OF,
    MAX_OUTPUT_TOKENS,
    MAX_REQUESTS,
    RECORDING_ID,
    SmokeFailure,
    main,
    run_smoke,
)
from app.db import load_tables_from_parquet, open_connection
from app.detector import compute_frame
from app.gtfs_etl import build_static_payload
from app.replay_export import ReplayRecording
from app.schemas import RecordingManifest

MODELS = {"anthropic": "claude-haiku-5-5", "openai": "gpt-4.1-mini"}


@pytest.fixture(scope="module")
def smoke_recording() -> ReplayRecording:
    # Compute the public smoke frame once, without replaying unrelated ticks per SDK case.
    fixture = Settings().fixtures_dir / RECORDING_ID
    manifest = RecordingManifest.model_validate_json((fixture / "manifest.json").read_text())
    with closing(open_connection(threads=1)) as con:
        load_tables_from_parquet(con, fixture)
        frame = compute_frame(con, AS_OF, recording_id=RECORDING_ID)
        static = build_static_payload(con)
    return ReplayRecording(manifest, static, (frame,), fixture)


@pytest.fixture
def replay_for_sdk_test(monkeypatch: pytest.MonkeyPatch, smoke_recording: ReplayRecording):
    monkeypatch.setattr(app_main, "load_replay_recordings", lambda *_args, **_kw: [smoke_recording])
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    for provider in MODELS:
        monkeypatch.delenv(f"{provider.upper()}_CUSTOM_HEADERS", raising=False)


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.usefixtures("replay_for_sdk_test")
def test_smoke_accepts_grounded_sdk_response(provider: str):
    model = MODELS[provider]
    key = "offline-test-key"
    calls = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        assert body["model"] == model
        assert request.headers["authorization"] == f"Bearer {key}"
        message = next(m["content"] for m in body["messages"] if m["role"] == "user")
        prompt = message if isinstance(message, str) else message[0]["text"]
        [evidence] = json.loads(prompt.split("\n", 1)[1])["evidence"]
        assert evidence["corridor_id"] == "market-chestnut"
        args = {
            "frame_id": "invented-by-model",
            "corridor_id": "invented-by-model",
            "as_of": 0,
            "source": "template",
            "headline": "Dock availability needs attention",
            "summary": evidence["summary"],
            "actions": ["Check availability before sending a rebalancing crew."],
            "evidence_ids": [evidence["evidence_id"]],
        }
        if provider == "anthropic":
            assert request.url.host == "api.anthropic.com"
            assert request.url.path == "/v1/messages"
            assert body["max_tokens"] == MAX_OUTPUT_TOKENS
            assert body["output_config"]["format"]["type"] == "json_schema"
            if calls == 1:
                args["evidence_ids"] = ["unknown-evidence"]
            return httpx2.Response(
                200,
                json={
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 200, "output_tokens": 100},
                    "content": [{"type": "text", "text": json.dumps(args)}],
                },
            )

        assert request.url.host == "api.openai.com"
        assert request.url.path == "/v1/chat/completions"
        assert body["max_completion_tokens"] == MAX_OUTPUT_TOKENS
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "usage": {"prompt_tokens": 200, "completion_tokens": 100, "total_tokens": 300},
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_test",
                                    "type": "function",
                                    "function": {
                                        "name": body["tools"][0]["function"]["name"],
                                        "arguments": json.dumps(args),
                                    },
                                }
                            ],
                        },
                    }
                ],
            },
        )

    def transport_response(request: httpx2.Request) -> httpx2.Response:
        try:
            return respond(request)
        except (AssertionError, KeyError, IndexError, ValueError, TypeError) as exc:
            pytest.fail(f"unexpected SDK request: {exc}")

    result = asyncio.run(
        run_smoke(provider, model, key, transport=httpx2.MockTransport(transport_response))
    )
    expected_calls = 2 if provider == "anthropic" else 1
    assert result == (
        f"PASS {provider} grounded model brief ({expected_calls} outbound provider request(s))"
    )
    assert calls == expected_calls


@pytest.mark.usefixtures("replay_for_sdk_test")
def test_smoke_rejects_fallback_and_caps_sdk_retries():
    calls = 0

    def unavailable(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(503, headers={"retry-after-ms": "1"})

    with pytest.raises(SmokeFailure, match=r"^template fallback after 2 outbound"):
        asyncio.run(
            run_smoke(
                "openai",
                MODELS["openai"],
                "offline-test-key",
                transport=httpx2.MockTransport(unavailable),
            )
        )
    assert calls == MAX_REQUESTS


@pytest.mark.parametrize("provider", MODELS)
def test_smoke_requires_opt_in_and_the_selected_key(
    provider: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    key_var = f"{provider.upper()}_API_KEY"
    monkeypatch.delenv(key_var, raising=False)
    args = ["--provider", provider, "--model", MODELS[provider]]
    with pytest.raises(SystemExit) as without_opt_in:
        main(args)
    assert without_opt_in.value.code == 2
    assert "required: --live" in capsys.readouterr().err

    with pytest.raises(SystemExit) as without_key:
        main(["--live", *args])
    assert without_key.value.code == 2
    assert f"{key_var} is missing" in capsys.readouterr().err
