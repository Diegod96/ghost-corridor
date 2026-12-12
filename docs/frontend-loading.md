# Frontend loading measurements

GC-08 compared the production frontend from `9be5acf` with the MapLibre split using the same Philadelphia rush-hour fixture. The build placed about 433 kB of gzipped JavaScript on the startup path, including MapLibre. The browser fetched that entry and evaluated it before the header rendered or replay data could start loading. MapLibre's worker loaded later, on the path to the first usable map.

## Production asset sizes

Vite build output in decimal kB, using the static demo build without timing probes.

| JavaScript | Before, minified / gzip | After, minified / gzip |
| --- | ---: | ---: |
| Startup entry | 1,512.79 / 433.18 | 409.49 / 128.26 |
| Map chunk | Included in entry | 1,104.74 / 305.39 |
| Entry and map combined | 1,512.79 / 433.18 | 1,514.23 / 433.65 |

The MapLibre worker is unchanged at 523.96 kB minified. The map chunk still triggers Vite's size warning. The split lowers startup JavaScript by 70% and adds a module request. MapLibre and its worker still have to load before the map can draw. The map CSS stays in the entry stylesheet, so styles are present when the map mounts. The first prototype used a Suspense boundary and sometimes waited roughly 300 ms after the chunk arrived before mounting the map. The final version mounts the component as soon as the import resolves.

## Browser timings

Median milliseconds from navigation, before → after. Each row used five runs per build.

| Network and CPU profile | Workload | Header in DOM | First contentful paint | First frame response | First usable map |
| --- | --- | ---: | ---: | ---: | ---: |
| Unthrottled | Default static replay | 136 → 40 | 144 → 68 | 363 → 268 | 681 → 333 |
| Unthrottled | Pinned static incident | 192 → 45 | 204 → 84 | 303 → 277 | 352 → 353 |
| Unthrottled | Live with local basemap fallback | 63 → 35 | 76 → 68 | 134 → 90 | 201 → 265 |
| Constrained | Default static replay | 2,624 → 1,125 | 2,648 → 1,140 | 3,149 → 1,641 | 3,690 → 3,883 |
| Constrained | Pinned static incident | 2,537 → 1,044 | 2,584 → 1,064 | 2,907 → 1,413 | 3,585 → 3,797 |
| Constrained | Live with local basemap fallback | 2,551 → 1,055 | 2,568 → 1,068 | 2,726 → 1,224 | 3,599 → 3,779 |

“First frame response” uses the end of the frame JSON request from Resource Timing. “First usable map” is the first idle event with a frame and visible corridor geometry. It excludes the initial empty canvas. Unthrottled samples varied across runs, particularly for default replay.

Under throttling, the first paint and the first frame response each arrived about 1.5 seconds earlier across all three workloads. The populated map arrived 180–212 ms later. The smaller entry lets the header and incident feed start early, while the map's additional request keeps MapLibre and its worker on the critical path. All 40 static replay timing runs made zero cross-origin requests.

## Reproducing the comparison

1. Build both revisions with the locked dependencies and the same Node, pnpm and Python versions. Run `make export-demo` for static replay. Run `pnpm --dir web build` for the live-capable build and serve it separately, because both commands write to `web/dist` by default.
2. Serve both revisions on loopback over HTTP with gzip enabled and the same `demo/` export. Open the root for default replay. For a pinned incident, open `/?mode=replay&recording=rush-hour-phl&asOf=1796650920&corridor=market-chestnut&selected=EV-GHOST-market-chestnut-963519`. For the controlled live workload, open `/?mode=live` against the live-capable build. Serve the exported `static.json` at `/api/static`, `frames/1796650920.json` at `/api/state`, and `{"mode":"live","feeds":{},"latest_tick_at":1796650920}` at `/api/health`. Block the OpenFreeMap style request on both revisions to exercise the local basemap.
3. Use Chrome with a 1440 × 900 viewport, reduced motion, and the HTTP cache disabled. Navigate to a blank page between runs. Alternate baseline and candidate order and collect five samples per combination. Run once with default network and CPU settings, then with 150 ms latency, 209,715 B/s download, 96,000 B/s upload and 4× CPU slowdown. These measurements used headless Chrome 158.0.8127.37 on an Apple M3 Max with ANGLE Metal, Node 22.14.0, pnpm 10.33.0, Python 3.12.16 and Vite 8.4.1.
4. Read `first-contentful-paint` from Paint Timing. Attach a `MutationObserver` before navigation to mark the first insertion of `.ops-header-bar` for shell timing. For the map metric, add the same temporary probe in both builds immediately after the existing MapLibre `load` handler in `CorridorMap.tsx`.

   ```ts
   map.on("idle", () => {
     const { frame, staticPayload } = latest.current;
     if (
       frame &&
       staticPayload &&
       !performance.getEntriesByName("gc-first-usable-map").length &&
       map.getLayer("gc-corridors-line") &&
       map.queryRenderedFeatures({ layers: ["gc-corridors-line"] }).length > 0
     ) {
       performance.mark("gc-first-usable-map");
     }
   });
   ```

5. Compare the navigation-relative medians and the request waterfall. Check that the baseline fetched the bundled entry and the candidate fetched the smaller entry plus `CorridorMap-*.js`. Capture all cross-origin and `/api/` requests in replay. The first-usable-map marker waits for geometry and a frame, so an empty canvas or a `load` event by itself cannot count.

## Behavior checks

- With the map chunk deliberately held, the static deep link resolved its selected incident and exposed an accessible loading message. When released, the map showed the selected callout. Keyboard selection, replay stepping and the recorded Copilot brief worked with zero cross-origin or API requests.
- A failed map chunk opened an alert and kept the incident feed usable. Forcing WebGL off exercised the existing coverage and incident fallback, including keyboard selection.
- The live-capable build exercised a successful style response and a forced style failure with recorded API responses. Live polling handled an ETag-based `304` and retained the frame. Live-to-replay and replay-to-live switches used their expected basemaps.
- A separate rendered pass checked the pinned replay map and callout at desktop and mobile widths and rendered the real OpenFreeMap style with the recorded live frame. Production transit feeds and screen-reader output were outside this run.
