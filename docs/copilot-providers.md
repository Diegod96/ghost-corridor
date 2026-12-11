# Configure and verify copilot providers

GhostCorridor uses `LLM_PROVIDER` (`anthropic` or `openai`) and `LLM_MODEL` (a model ID
that supports tool calls). Supply the selected provider's key through the process
environment using `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`. For local development, load
the variables through your existing project secret configuration before `make dev-backend`.
Keep keys out of command arguments and committed files.

In `MODE=replay`, the backend uses deterministic template briefs by default. Set
`ALLOW_REPLAY_AI=1` before starting a fresh backend process to enable provider calls in
replay. In `MODE=live`, configured provider calls for live frames are subject to the
live brief rate and daily limits. The static demo always uses precomputed template briefs.

## Run the live smoke checks

From the repository root, run each command only when its provider key is already available.
Use a model your account can access. These are example IDs from the
[Anthropic model catalog](https://platform.claude.com/docs/en/about-claude/models/overview)
and [OpenAI model catalog](https://developers.openai.com/api/docs/models/gpt-4.1-mini).

```sh
uv run --locked --directory backend python -m app.copilot_smoke --live --provider anthropic --model claude-haiku-5-5
uv run --locked --directory backend python -m app.copilot_smoke --live --provider openai --model gpt-4.1-mini
```

Each command starts the replay API in-process and posts one `/api/brief` request for
one Market–Chestnut evidence record from the committed, schedule-seeded Philadelphia
fixture. It sends the brief prompt to the provider's direct HTTPS endpoint using the
same provider adapter and grounding validator as the backend. The check uses no listening
server, live transit polling, or network proxy. It refuses base URL and custom header
overrides. The call can incur provider charges. Each invocation allows at most two outbound
requests, including retries, with a 512-token output limit per request and a 15-second total
provider timeout.

An exit code of `0` with `PASS … grounded model brief` means `/api/brief` returned
`source=llm` with the expected provider, model, frame, and valid evidence citations.
An HTTP 200 with `source=template` returns exit `1`, as do other check failures.
Missing configuration or missing `--live` returns exit `2` before any provider call.
The command prints status and the outbound request count on pass or fallback. It omits
keys, provider response bodies, and generated brief text.

## Run the offline checks

```sh
uv run --locked --directory backend pytest tests/test_copilot_smoke.py tests/test_phase3_server.py
make verify
```

The offline smoke tests exercise both SDK adapters, grounding, template fallback, and the
request cap with an in-process mock transport. A passing offline run leaves live API access
and model behavior to be verified with the two commands above.
