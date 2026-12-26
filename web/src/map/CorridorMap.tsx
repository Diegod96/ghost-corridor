import { createPortal } from "react-dom";
import { Icon } from "../components/Icon";
import { EVIDENCE_KIND_META } from "../lib/time";
import { placeLabels } from "./placeLabels";
import { corridorColor } from "./colors";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { GPUInitializationError, Map as MapLibreMap, Marker, setWorkerUrl } from "maplibre-gl";
import workerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url";
import type { AppMode, CorridorFrame, EvidenceRecord, StaticPayload } from "../api/client";
import {
  attachOverlayLayers,
  corridorBounds,
  createBareStyle,
  filterEvidence,
  resolveEvidenceCoords,
  updateOverlayData,
  type MapTheme,
} from "./bareStyle";

setWorkerUrl(workerUrl);

export interface CorridorMapProps {
  mode: AppMode;
  staticPayload: StaticPayload | null;
  frame: CorridorFrame | null;
  corridor: string | null;
  selectedId: string | null;
  onSelectEvidence: (evidenceId: string | null) => void;
  /** Optional override for testing/drills (defaults to 4000ms) */
  liveStyleTimeoutMs?: number;
}

type MapStatus = "loading" | "ready" | "webgl-unavailable";
/** bare: local style (replay). live-loading/live-basemap: OpenFreeMap. bare-fallback: live style failed or timed out. */
type BasemapStatus = "bare" | "live-loading" | "live-basemap" | "bare-fallback";

const OPENFREEMAP_STYLES: Record<MapTheme, string> = {
  dark: "https://tiles.openfreemap.org/styles/dark",
  light: "https://tiles.openfreemap.org/styles/positron",
};
const DEFAULT_LIVE_TIMEOUT_MS = 4000;
const PHILLY_CENTER: [number, number] = [-75.1652, 39.9526];
type LngLat = [number, number];
type Bbox = [number, number, number, number];

// ---------------------------------------------------------------------------
// Environment helpers
// ---------------------------------------------------------------------------

function hasWebGL(): boolean {
  try {
    const canvas = document.createElement("canvas");
    const gl = canvas.getContext("webgl2") ?? canvas.getContext("webgl");
    if (!gl) return false;
    gl.getExtension("WEBGL_lose_context")?.loseContext();
    return true;
  } catch {
    return false;
  }
}

function isWebGLFailure(err: unknown): boolean {
  if (err instanceof GPUInitializationError) return true;
  return err instanceof Error && /webgl/i.test(err.message) && /(context|support|initiali[sz])/i.test(err.message);
}

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
}

function useSystemTheme(): MapTheme {
  const query = "(prefers-color-scheme: dark)";
  const [theme, setTheme] = useState<MapTheme>(() =>
    typeof window !== "undefined" && window.matchMedia?.(query).matches ? "dark" : "light",
  );
  useEffect(() => {
    const mql = window.matchMedia?.(query);
    if (!mql) return;
    const onChange = () => setTheme(mql.matches ? "dark" : "light");
    onChange();
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, []);
  return theme;
}

function validBbox(bbox: number[] | undefined): Bbox | null {
  if (!bbox || bbox.length !== 4 || !bbox.every(Number.isFinite)) return null;
  const [w, s, e, n] = bbox;
  return w < e && s < n ? [w, s, e, n] : null;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

export function CorridorMap({
  mode,
  staticPayload,
  frame,
  corridor,
  selectedId,
  onSelectEvidence,
  liveStyleTimeoutMs,
}: CorridorMapProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const theme = useSystemTheme();
  const [status, setStatus] = useState<MapStatus>("loading");
  const [basemap, setBasemapState] = useState<BasemapStatus>(mode === "live" ? "live-loading" : "bare");

  // Latest props for map event handlers registered once.
  const latest = useRef({ mode, staticPayload, frame, corridor, selectedId, onSelectEvidence, theme, liveStyleTimeoutMs });
  useEffect(() => {
    latest.current = { mode, staticPayload, frame, corridor, selectedId, onSelectEvidence, theme, liveStyleTimeoutMs };
  });

  const basemapRef = useRef<BasemapStatus>(basemap);
  const appliedKeyRef = useRef<string | null>(null);
  const generationRef = useRef(0);
  const pendingLiveRef = useRef<number | null>(null);
  const timerRef = useRef<number | null>(null);
  const setBasemap = useCallback((next: BasemapStatus) => {
    basemapRef.current = next;
    setBasemapState(next);
  }, []);

  const overlayOpts = () => {
    const p = latest.current;
    return { activeCorridor: p.corridor, frame: p.frame };
  };

  const clearTimer = () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = null;
  };

  const fallBackToBare = useCallback(
    (map: MapLibreMap, generation: number) => {
      if (pendingLiveRef.current !== generation || generationRef.current !== generation) return;
      pendingLiveRef.current = null;
      clearTimer();
      const p = latest.current;
      map.setStyle(createBareStyle(p.staticPayload, p.theme, overlayOpts()), { diff: false });
      setBasemap("bare-fallback");
    },
    [setBasemap],
  );

  /** Point the map at the basemap for (mode, theme). Replay never touches a remote URL. */
  const applyBasemap = useCallback(
    (map: MapLibreMap, nextMode: AppMode, nextTheme: MapTheme, initial: boolean) => {
      const generation = ++generationRef.current;
      clearTimer();
      pendingLiveRef.current = null;
      appliedKeyRef.current = `${nextMode}:${nextTheme}`;
      const p = latest.current;

      if (nextMode === "replay") {
        if (!initial) {
          map.setStyle(createBareStyle(p.staticPayload, nextTheme, overlayOpts()), {
            diff: basemapRef.current === "bare",
          });
        }
        setBasemap("bare");
        return;
      }

      pendingLiveRef.current = generation;
      setBasemap("live-loading");
      if (!initial) map.setStyle(OPENFREEMAP_STYLES[nextTheme], { diff: false });
      timerRef.current = window.setTimeout(
        () => fallBackToBare(map, generation),
        p.liveStyleTimeoutMs ?? DEFAULT_LIVE_TIMEOUT_MS,
      );
    },
    [fallBackToBare, setBasemap],
  );

  // Create the map once; data/selection/mode changes update it in place.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    if (!hasWebGL()) {
      setStatus("webgl-unavailable");
      return;
    }

    const p = latest.current;

    let map: MapLibreMap;
    try {
      map = new MapLibreMap({
        container,
        style:
          p.mode === "live"
            ? OPENFREEMAP_STYLES[p.theme]
            : createBareStyle(p.staticPayload, p.theme, overlayOpts()),
        center: PHILLY_CENTER, zoom: 12,
      });
    } catch (err) {
      console.warn("MapLibre could not start", err);
      setStatus("webgl-unavailable");
      return;
    }
    mapRef.current = map;

    const teardown = () => {
      clearTimer();
      pendingLiveRef.current = null;
      if (mapRef.current === map) {
        mapRef.current = null;
        appliedKeyRef.current = null;
        map.remove();
      }
    };

    map.on("load", () => setStatus("ready"));
    map.on("style.load", () => {
      const generation = generationRef.current;
      const q = latest.current;
      if (pendingLiveRef.current === generation) {
        pendingLiveRef.current = null;
        clearTimer();
        attachOverlayLayers(map, q.staticPayload, q.theme, overlayOpts());
        setBasemap("live-basemap");
      } else {
        // Bare style was built from props at setStyle time; catch up on anything since.
        updateOverlayData(map, q.staticPayload, overlayOpts());
      }
    });
    map.on("error", ({ error }) => {
      if (isWebGLFailure(error)) {
        console.warn("WebGL unavailable for corridor map", error);
        teardown();
        setStatus("webgl-unavailable");
        return;
      }
      // Any style/tile/sprite error before the live style finishes: use local geometry now.
      const pending = pendingLiveRef.current;
      if (pending !== null) fallBackToBare(map, pending);
    });

    applyBasemap(map, p.mode, p.theme, true);
    return teardown;
    // Created once on purpose: later prop changes go through the effects below.
  }, []);

  // Mode or system theme changed: swap basemap without recreating the map.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || appliedKeyRef.current === `${mode}:${theme}`) return;
    applyBasemap(map, mode, theme, false);
  }, [mode, theme, applyBasemap]);

  // Data: push into GeoJSON sources (no-op while a live style is still loading; style.load catches up).
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    try {
      updateOverlayData(map, staticPayload, { activeCorridor: corridor, frame });
    } catch (err) {
      console.warn("Corridor map data update skipped", err);
    }
  }, [staticPayload, frame, corridor]);

  const visibleEvidence = useMemo(() => filterEvidence(frame?.evidence, corridor), [frame, corridor]);

  const bounds = useMemo(() => corridorBounds(staticPayload, corridor) ?? validBbox(staticPayload?.bbox), [staticPayload, corridor]);
  const fit = useCallback((animate: boolean) => {
    const map = mapRef.current;
    if (!map || !bounds || !map.getContainer().clientHeight) return;
    const { clientHeight, clientWidth } = map.getContainer();
    const small = clientHeight < 400 || clientWidth < 500;
    const padding = small
      ? { top: Math.min(95, clientHeight / 2), bottom: 26, left: 32, right: 50 }
      : { top: 98, bottom: 106, left: 86, right: 86 };
    map.fitBounds(bounds, { padding, maxZoom: 15, duration: animate && !prefersReducedMotion() ? 450 : 0 });
  }, [bounds]);

  // A recording also contains stations far beyond the four monitored bus lines.
  // Fit the lines, then follow an explicit selection even when it is outside them.
  const chosen = visibleEvidence.find((ev) => ev.evidence_id === selectedId);
  const selectedCoords = chosen ? resolveEvidenceCoords(chosen, staticPayload) : null;
  const focusKey = selectedCoords ? selectedId : null;
  const previousFit = useRef<typeof fit | null>(null);
  useEffect(() => {
    const map = mapRef.current;
    if (!map || status !== "ready") return;
    const position = (reset: boolean) => {
      if (!map.getContainer().clientHeight) return;
      const { staticPayload, frame, selectedId, corridor } = latest.current;
      const ev = filterEvidence(frame?.evidence, corridor).find((item) => item.evidence_id === selectedId);
      const coords = ev && resolveEvidenceCoords(ev, staticPayload);
      if (reset || !coords) fit(false);
      if (coords) {
        const canvas = map.getContainer();
        const height = canvas.clientHeight;
        let offset = height < 250 ? Math.min(52, height / 2 - 14) : 0;
        // A second pin just above the selection can straddle the compact filter row.
        // Pan only enough to clear it, without pulling offscreen reports into the row.
        const filter = canvas.closest(".app-map")?.querySelector(".ops-corridor-filter");
        if (offset && filter) {
          const top = filter.getBoundingClientRect().bottom - canvas.getBoundingClientRect().top;
          const center = map.project(coords);
          for (const item of filterEvidence(frame?.evidence, corridor)) {
            const location = resolveEvidenceCoords(item, staticPayload);
            if (!location) continue;
            const y = height / 2 + offset + map.project(location).y - center.y;
            if (y >= 44 && y < top + 44) offset = Math.min(height / 2 - 14, offset + top + 44 - y);
          }
        }
        map.easeTo({ center: coords, offset: [0, offset], duration: prefersReducedMotion() ? 0 : 350 });
      }
    };
    position(previousFit.current !== fit);
    previousFit.current = fit;
    const resize = () => position(true);
    map.on("resize", resize);
    return () => { map.off("resize", resize); };
  }, [fit, focusKey, status]);

  if (status === "webgl-unavailable") {
    return (
      <div className="corridor-map" data-map-status={status}>
        <MapFallbackPanel
          staticPayload={staticPayload}
          evidence={visibleEvidence}
          corridor={corridor}
          selectedId={selectedId}
          onSelectEvidence={onSelectEvidence}
        />
      </div>
    );
  }

  return (
    <div className="corridor-map" data-map-status={status} data-basemap={basemap}>
      <div ref={containerRef} className="map-canvas" />
      {basemap === "bare-fallback" && (
        <div className="map-basemap-badge" role="status" title="Basemap unavailable · Local geometry">
          <span>Basemap unavailable · Local geometry</span><b aria-hidden="true">Local map</b>
        </div>
      )}
      {status === "ready" && mapRef.current && (
        <MapPins map={mapRef.current} evidence={visibleEvidence} staticPayload={staticPayload}
          selectedId={selectedId} corridor={corridor} onSelectEvidence={onSelectEvidence} />
      )}
      <div className="map-controls">
        <button aria-label="Zoom in" onClick={() => mapRef.current?.zoomIn()}><Icon name="add" /></button>
        <button aria-label="Zoom out" onClick={() => mapRef.current?.zoomOut()}><Icon name="minus" /></button>
        <button aria-label="Fit corridors" onClick={() => fit(true)}><Icon name="fit" /></button>
      </div>
      <details className="map-key">
        <summary><Icon name="key" size={16} /> Map key</summary>
        <span><i /> SEPTA stop</span>
        <span><i /> Indego station</span>
        <span><Icon name="bus" /> Bus incident</span>
        <span><Icon name="bike" /> Dock forecast</span>
        <small>Select a numbered pin again to cycle through nearby reports. Zoom in to separate locations.</small>
      </details>
    </div>
  );
}

function MapFallbackPanel({
  staticPayload,
  evidence,
  corridor,
  selectedId,
  onSelectEvidence,
}: {
  staticPayload: StaticPayload | null;
  evidence: EvidenceRecord[];
  corridor: string | null;
  selectedId: string | null;
  onSelectEvidence: (evidenceId: string | null) => void;
}) {
  const corridors = staticPayload?.corridors ?? [];
  return (
    <section
      className="map-fallback"
      role="region"
      aria-label="Corridor map fallback"
    >
      <p>WebGL unavailable. Use the lists to explore this map.</p>
      <h3>Corridor coverage</h3>
      <ul>
        {corridors.map((c) => (
          <li key={c.corridor_id} aria-current={c.corridor_id === corridor ? "true" : undefined}>
            <strong>{c.name}</strong> · routes {c.route_ids.join(", ")} · {c.stop_ids.length} stops · {c.station_ids.length} Indego docks
          </li>
        ))}
      </ul>
      <h3>Incidents ({evidence.length})</h3>
      {evidence.map((ev) => {
        const coords = resolveEvidenceCoords(ev, staticPayload);
        const selected = ev.evidence_id === selectedId;
        return (
          <button key={ev.evidence_id} data-evidence-id={ev.evidence_id} aria-pressed={selected}
            onClick={() => onSelectEvidence(selected ? null : ev.evidence_id)}>
            <strong>{EVIDENCE_KIND_META[ev.kind].label}</strong> {ev.summary}
            <code>{ev.evidence_id}</code>
            {coords && <small>{coords[1].toFixed(5)}, {coords[0].toFixed(5)}</small>}
          </button>
        );
      })}
    </section>
  );
}

// MapLibre owns the position, React owns the button and its accessible state.
function MapMarker({ map, coords: [lon, lat], children }: { map: MapLibreMap; coords: LngLat; children: ReactNode }) {
  const [element] = useState(() => document.createElement("div"));
  const marker = useRef<Marker | null>(null);
  useLayoutEffect(() => {
    const pin = new Marker({ element, anchor: "bottom" });
    marker.current = pin;
    return () => {
      const focused = element.contains(document.activeElement)
        ? element.querySelector<HTMLButtonElement>(".map-pin")?.dataset.evidenceId : null;
      pin.remove();
      marker.current = null;
      // A zoom can replace a group entirely. Keep keyboard navigation on the same report.
      if (focused) queueMicrotask(() => {
        if (document.activeElement !== document.body) return;
        const id = CSS.escape(focused);
        const target = document.querySelector<HTMLButtonElement>(`.map-pin[data-evidence-id="${id}"]`)
          ?? document.querySelector<HTMLButtonElement>(`.incident-card[data-evidence-id="${id}"]`);
        target?.focus();
      });
    };
  }, [element, map]);
  useLayoutEffect(() => {
    const pin = marker.current;
    if (!pin) return;
    pin.setLngLat([lon, lat]);
    if (!element.isConnected) pin.addTo(map);
  }, [element, map, lon, lat]);
  return createPortal(children, element);
}

function MapPins({ map, evidence, staticPayload, corridor, selectedId, onSelectEvidence }: {
  map: MapLibreMap;
  evidence: EvidenceRecord[];
} & Pick<CorridorMapProps, "staticPayload" | "selectedId" | "corridor" | "onSelectEvidence">) {
  // Recompute screen-space clusters after the camera settles. Zooming separates nearby reports.
  const [, setView] = useState(0);
  useEffect(() => {
    const refresh = () => setView((n) => n + 1);
    map.on("moveend", refresh);
    return () => { map.off("moveend", refresh); };
  }, [map]);

  useLayoutEffect(() => {
    const canvas = map.getContainer();
    const layout = () => placeLabels(canvas);
    const observer = new ResizeObserver(layout);
    canvas.closest(".app-map")?.querySelectorAll(
      ".map-key, .map-basemap-badge, .ops-corridor-filter, .maplibregl-ctrl-attrib, .map-label, .map-pin strong",
    ).forEach((node) => observer.observe(node));
    const pending = requestAnimationFrame(layout);
    map.on("moveend", layout);
    return () => {
      cancelAnimationFrame(pending);
      observer.disconnect();
      map.off("moveend", layout);
    };
  });

  const groups: { coords: LngLat; point: ReturnType<MapLibreMap["project"]>; items: EvidenceRecord[] }[] = [];
  for (const ev of evidence) {
    const coords = resolveEvidenceCoords(ev, staticPayload);
    if (!coords) continue;
    const point = map.project(coords);
    const group = groups.find((g) => g.point.dist(point) < 44);
    if (group) group.items.push(ev);
    else groups.push({ coords, point, items: [ev] });
  }

  const { clientWidth, clientHeight } = map.getContainer();
  return (
    <>
      {staticPayload?.corridors.map((line) => {
        if (corridor && line.corridor_id !== corridor) return null;
        // Place labels on opposite sides of the parallel routes and away from the Broad/Girard intersection.
        const atEnd = line.corridor_id === "broad" || line.corridor_id === "girard";
        const point = line.coordinates.at(atEnd ? -1 : 0);
        if (!point) return null;
        return (
          <MapMarker key={line.corridor_id} map={map} coords={[point[0], point[1]]}>
            <span className="map-label" data-line={line.corridor_id} style={{ borderColor: corridorColor(line.corridor_id) }}>
              <Icon name="bus" size={15} />{line.route_ids.join(" / ")}
            </span>
          </MapMarker>
        );
      })}
      {groups.map(({ coords, point: anchor, items }) => {
        const index = items.findIndex((ev) => ev.evidence_id === selectedId);
        const active = index >= 0;
        const ev = items[Math.max(index, 0)];
        const position = active ? resolveEvidenceCoords(ev, staticPayload) ?? coords : coords;
        // A selected member can be visible even when the first pin in its group is offscreen.
        const point = active ? map.project(position) : anchor;
        const offscreen = point.x < 18 || point.x > clientWidth - 18 || point.y < 44 || point.y > clientHeight;
        // Keep the focused group mounted while the camera pans to its next member.
        // An offscreen selection must not create an invisible tab stop.
        if (offscreen && !active) return null;
        const meta = EVIDENCE_KIND_META[ev.kind];
        const next = items[(index + 1) % items.length];
        const label = `${meta.label} · ${ev.summary} · ${staticPayload?.corridors.find((line) => line.corridor_id === ev.corridor_id)?.name ?? ev.corridor_id}`;
        return (
          <MapMarker key={coords.join(",")} map={map} coords={position}>
            <button className="map-pin" tabIndex={offscreen ? -1 : 0} data-category={meta.category} data-evidence-id={ev.evidence_id}
              aria-pressed={active} title={label}
              aria-label={items.length > 1 ? `${label} · ${items.length} reports here, select to cycle` : label}
              onClick={() => onSelectEvidence(active && items.length === 1 ? null : next.evidence_id)}>
              <Icon name={meta.category === "dock" ? "bike" : "bus"} size={19} />
              {items.length > 1 && <span>{items.length}</span>}
              {active && <strong>{meta.label}{ev.route_id ? ` · Route ${ev.route_id}` : ""}</strong>}
            </button>
          </MapMarker>
        );
      })}
    </>
  );
}
