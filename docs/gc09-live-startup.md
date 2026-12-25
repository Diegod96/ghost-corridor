# GC-09 live startup run notes

On December 11, 2026, the Fly trial machine started at 18:20:37 ET. Uvicorn logged that it was waiting for application startup at 18:21:07 ET. Fly stopped the machine at the five-minute trial limit with no startup completion in the supplied logs. The homepage and `/api/health` returned 503 during that run.

## Local comparison

Three fresh containers per image ran on Docker Desktop Linux arm64 on an Apple M3 Max with `--cpus=1 --memory=1g --network none` and `MODE=live`. The baseline was `cc70126`. Both images used the same 30-tick Philadelphia fixture, locked dependencies, and instrumented Uvicorn startup. The probe timed the import of `app.main`, Uvicorn's startup through socket bind, and the first loopback HTTP 200 from `/api/health`. It held network static refresh pending while retaining the normal fixture static seed. Each run used a fresh application process with the host filesystem cache left in place.

| Median of three runs | Baseline | Build-time replay |
| --- | ---: | ---: |
| App import | 0.699 s | 0.714 s |
| Uvicorn startup through listen | 6.976 s | 0.188 s |
| Replay preparation within startup | 6.825 s | 0.008 s |
| Replay detector within replay preparation | 6.665 s, 30 calls | 0 calls |
| Live fixture static-table seed | 0.083 s | 0.094 s |
| Process probe start through first health HTTP 200 | 7.712 s | 0.942 s |
| Peak process RSS during the probe | 251 MiB | 181 MiB |

Both images served the SPA, static payload, and the replay manifest and selected frame. During the pending refresh, Live had zero published frames, `/api/state` returned 404, and core and linkage readiness were false. A separate network-disabled smoke check exercised the built image's Docker `CMD`.

## Build and fallback

The network-disabled Docker step took 8.5 seconds on this build and produced a 187 KiB artifact. The local image grew by about 226 KiB. The server validates the artifact and checks a fingerprint of the fixture manifests and Parquet tables, backend source, and dependency lockfile. It resolves each recording's fixture directory relative to the configured fixture root. It recomputes replay from the configured fixtures if the artifact is missing, invalid, or out of date. That fallback adds the original computation cost at startup.

Local development can run as usual. To exercise the image's loading path outside Docker, generate the bundle with `uv run --directory backend python -m app.replay_export --startup-bundle .cache/replay-startup.json` before starting the server. The `--out` CLI still generates the public static demo.

## Hosted verification

The Fly trial has since ended and the hosted app no longer loads. Fly cold start, health through the Fly proxy, static refresh against live feeds, and detector warmup remain unverified there. The trial's five-minute lifetime prevented observing a full detector warmup. The local benchmark measures replay's contribution to startup and cannot account for all of the earlier hosted delay.
