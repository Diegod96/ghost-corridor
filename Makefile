.PHONY: verify verify-browser export-openapi export-demo deploy-demo dev-backend dev-web probe-feeds

UV := uv run --directory backend
# 0 runs the suite serially.
PYTEST_WORKERS ?= 3

verify:
	$(UV) ruff check
	$(UV) ty check
	$(UV) pytest -n $(PYTEST_WORKERS)
	$(UV) python -m app.export_openapi | diff -u web/openapi.json -
	pnpm --dir web exec openapi-typescript openapi.json -o src/api/schema.d.ts --check
	pnpm --dir web typecheck && pnpm --dir web build

verify-browser:
	pnpm --dir web test:e2e

export-openapi:
	$(UV) python -m app.export_openapi --out ../web/openapi.json
	pnpm --dir web exec openapi-typescript openapi.json -o src/api/schema.d.ts

export-demo:
	VITE_STATIC_DEMO=true pnpm --dir web build
	$(UV) python -m app.replay_export --out ../web/dist/demo

deploy-demo: export-demo
	cd web && cf deploy ./dist --dry-run
	printf '{"name":"ghost-corridor-demo","compatibilityDate":"2026-12-01","assets":{"notFoundHandling":"none"}}\n' > web/.cloudflare/output/v1/workers/default/worker.config.json
	cd web && cf deploy --prebuilt

dev-backend:
	$(UV) uvicorn app.main:app --reload --port 8000

dev-web:
	pnpm --dir web dev

probe-feeds:
	$(UV) python scripts/probe_feeds.py
