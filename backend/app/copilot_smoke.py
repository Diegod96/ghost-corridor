"""Opt-in provider smoke check through the replay API and production copilot."""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence

import httpx
import httpx2
from pydantic_ai import ModelRetry

from app.config import Settings
from app.copilot import allowed_evidence, build_model, validate_brief_grounding
from app.schemas import BriefRequest, CorridorFrame, ShiftBrief

RECORDING_ID = "rush-hour-phl"
AS_OF = 1796650560
CORRIDOR_ID = "market-chestnut"
MAX_REQUESTS = 2
MAX_OUTPUT_TOKENS = 512
TIMEOUT_S = 15.0
ENDPOINTS = {
    "anthropic": ("https://api.anthropic.com", "/v1/messages"),
    "openai": ("https://api.openai.com/v1", "/chat/completions"),
}


class SmokeFailure(RuntimeError):
    """A diagnostic safe to print without SDK error details or model output."""


async def run_smoke(
    provider: str,
    model_name: str,
    api_key: str,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> str:
    from app.main import create_app

    base_url, path = ENDPOINTS[provider]
    endpoint = httpx2.URL(base_url + path)
    requests = 0

    async def admit_request(request: httpx2.Request) -> None:
        # Count physical requests, including retries inside either SDK.
        nonlocal requests
        if request.method != "POST" or request.url.copy_with(query=None) != endpoint:
            raise RuntimeError("provider request outside the smoke endpoint")
        if requests >= MAX_REQUESTS:
            raise RuntimeError("provider request budget exhausted")
        requests += 1

    settings = Settings(
        mode="replay",
        allow_replay_ai=True,
        llm_provider=provider,
        llm_model=model_name,
        llm_base_url=base_url,
        llm_timeout_s=TIMEOUT_S,
        anthropic_api_key=api_key if provider == "anthropic" else None,
        openai_api_key=api_key if provider == "openai" else None,
    )
    async with httpx2.AsyncClient(
        transport=transport,
        timeout=TIMEOUT_S,
        follow_redirects=False,
        trust_env=False,
        event_hooks={"request": [admit_request]},
    ) as provider_client:
        resolved = build_model(
            settings, http_client=provider_client, model_settings={"max_tokens": MAX_OUTPUT_TOKENS}
        )
        if resolved is None:
            raise SmokeFailure("provider model could not be configured")
        app = create_app(
            settings,
            model_override=resolved.model,
            provider_override=resolved.provider,
            model_name_override=resolved.model_name,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://smoke.local"
            ) as client,
        ):
            state = await client.get(f"/api/replay/{RECORDING_ID}/state", params={"asOf": AS_OF})
            state.raise_for_status()
            frame = CorridorFrame.model_validate(state.json())
            if len(allowed_evidence(frame, CORRIDOR_ID)) != 1:
                raise SmokeFailure("expected exactly one evidence record in the smoke corridor")
            request = BriefRequest(
                mode="replay",
                frame_id=frame.frame_id,
                corridor_id=CORRIDOR_ID,
                recording_id=RECORDING_ID,
            )
            response = await client.post("/api/brief", json=request.model_dump(mode="json"))
            response.raise_for_status()

    brief = ShiftBrief.model_validate(response.json())
    if brief.source == "template":
        raise SmokeFailure(f"template fallback after {requests} outbound provider request(s)")
    if (
        requests == 0
        or (brief.provider, brief.model) != (provider, model_name)
        or (brief.frame_id, brief.corridor_id, brief.as_of) != (frame.frame_id, CORRIDOR_ID, AS_OF)
        or not (brief.headline.strip() and brief.summary.strip())
    ):
        raise SmokeFailure("model brief did not match the smoke request")
    try:
        validate_brief_grounding(brief, frame, CORRIDOR_ID)
    except ModelRetry:
        raise SmokeFailure("model brief failed the grounding check") from None
    return f"PASS {provider} grounded model brief ({requests} outbound provider request(s))"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="allow billed API calls")
    parser.add_argument("--provider", required=True, choices=ENDPOINTS)
    parser.add_argument("--model", required=True, help="provider model ID available to this key")
    args = parser.parse_args(argv)
    provider = args.provider.upper()
    key_var = f"{provider}_API_KEY"
    api_key = os.getenv(key_var, "").strip()
    if not api_key:
        parser.error(f"{key_var} is missing from the process environment")
    if not args.model.strip():
        parser.error("--model must be a nonempty model ID")
    for name in ("LLM_BASE_URL", f"{provider}_BASE_URL", f"{provider}_CUSTOM_HEADERS"):
        if os.getenv(name):
            parser.error(f"unset {name} for this direct provider check")

    # SDK diagnostics can include request or response content. Print controlled results only.
    logging.disable(logging.CRITICAL)
    try:
        print(asyncio.run(run_smoke(args.provider, args.model.strip(), api_key)))
    except SmokeFailure as exc:
        print(f"FAIL {args.provider} {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - keep SDK and response details out of CLI output
        print(f"FAIL {args.provider} {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
