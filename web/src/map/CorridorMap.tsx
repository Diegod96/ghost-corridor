import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { GPUInitializationError, Map as MapLibreMap, Marker, setWorkerUrl } from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import workerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url";
import type { AppMode, CorridorFrame, EvidenceRecord, StaticPayload } from "../api/client";
import {
  CANCELED_KINDS,
  EVIDENCE_CIRCLE_LAYER,
  EVIDENCE_COLORS,
  EVIDENCE_LABELS,
  EXPECTED_KINDS,
  PRESSURE_COLORS,
  attachOverlayLayers,
  corridorBounds,
  corridorColor,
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
const RING_COLORS: Record<MapTheme, string> = { dark: "#facc15", light: "#1d4ed8" };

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
// HTML marker DOM (built with createElement/textContent only; no innerHTML)
// ---------------------------------------------------------------------------

type MarkerVariant = "expected" | "canceled";

interface MarkerEntry {
  marker: Marker;
  el: HTMLButtonElement;
  ring: HTMLSpanElement;
  pill: HTMLSpanElement;
  chip: HTMLSpanElement;
  variant: MarkerVariant;
  hovered: boolean;
  selected: boolean;
}

function setStyles(el: HTMLElement, styles: Partial<CSSStyleDeclaration>) {
  Object.assign(el.style, styles);
}

function el<K extends keyof HTMLElementTagNameMap>(tag: K, className?: string, text?: string): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function chipText(ev: EvidenceRecord): string {
  return [ev.route_id ? `Route ${ev.route_id}` : null, ev.evidence_id].filter(Boolean).join(" · ");
}

function createMarkerEntry(variant: MarkerVariant, onClick: (id: string) => void): MarkerEntry {
  const button = el("button", `gc-marker gc-marker--${variant}`);
  button.type = "button";
  setStyles(button, {
    display: "flex",
    flexDirection: "column",
    alignItems: "center",
    gap: "2px",
    padding: "0",
    border: "0",
    background: "none",
    cursor: "pointer",
    font: "600 10px/1.2 system-ui, sans-serif",
  });

  const ring = el("span", "gc-marker__ring");
  setStyles(ring, { position: "relative", width: "18px", height: "18px", borderRadius: "50%", boxSizing: "border-box" });
  if (variant === "canceled") {
    for (const angle of [45, -45]) {
      const strike = el("span", "gc-marker__strike");
      setStyles(strike, {
        position: "absolute",
        left: "6px",
        top: "-1px",
        width: "2px",
        height: "16px",
        background: EVIDENCE_COLORS.canceled,
        transform: `rotate(${angle}deg)`,
      });
      ring.append(strike);
    }
  }

  const pill = el("span", "gc-marker__pill", variant === "expected" ? "Expected here" : "Announced canceled");
  setStyles(pill, {
    padding: "1px 6px",
    borderRadius: "999px",
    whiteSpace: "nowrap",
    background: "var(--bg, #ffffff)",
    color: "var(--fg, #1a1d23)",
  });

  const chip = el("span", "gc-marker__chip");
  setStyles(chip, {
    display: "none",
    padding: "1px 6px",
    borderRadius: "4px",
    whiteSpace: "nowrap",
    fontWeight: "500",
    background: "var(--fg, #1a1d23)",
    color: "var(--bg, #ffffff)",
  });

  button.append(ring, pill, chip);

  const entry: MarkerEntry = {
    // anchor "top" + offset puts the ring's centre (not the label stack's) on the coordinate.
    marker: new Marker({ element: button, anchor: "top", offset: [0, -9] }),
    el: button,
    ring,
    pill,
    chip,
    variant,
    hovered: false,
    selected: false,
  };
  button.addEventListener("click", (e) => {
    e.stopPropagation();
    const id = button.dataset.evidenceId;
    if (id) onClick(id);
  });
  button.addEventListener("mouseenter", () => {
    entry.hovered = true;
    entry.chip.style.display = "inline-block";
  });
  button.addEventListener("mouseleave", () => {
    entry.hovered = false;
    entry.chip.style.display = entry.selected ? "inline-block" : "none";
  });
  return entry;
}

function paintMarkerEntry(entry: MarkerEntry, ev: EvidenceRecord, selected: boolean, theme: MapTheme) {
  const { el: button, ring, pill, chip, variant } = entry;
  const label = EVIDENCE_LABELS[ev.kind];
  const color = variant === "canceled" ? EVIDENCE_COLORS.canceled : corridorColor(ev.corridor_id);

  entry.selected = selected;
  button.dataset.evidenceId = ev.evidence_id;
  button.dataset.kind = ev.kind;
  button.setAttribute("aria-pressed", String(selected));
  button.setAttribute("aria-label", `${ev.evidence_id}: ${label}. ${ev.summary}`);
  button.title = `${ev.evidence_id} · ${label}`;
  button.style.zIndex = selected ? "3" : "1";

  setStyles(ring, {
    border: variant === "expected" ? `2px dashed ${color}` : `2px solid ${color}`,
    background: variant === "expected" ? "transparent" : "var(--bg, #ffffff)",
    boxShadow: selected ? `0 0 0 3px ${RING_COLORS[theme]}` : "none",
  });
  setStyles(pill, {
    border: variant === "expected" ? `1px dashed ${color}` : `1px solid ${color}`,
    textDecoration: "none",
    color: variant === "canceled" ? color : "var(--fg, #1a1d23)",
  });
  chip.textContent = chipText(ev);
  chip.style.display = selected || entry.hovered ? "inline-block" : "none";
}

function createCallout(ev: EvidenceRecord, theme: MapTheme, onClose: () => void): HTMLDivElement {
  const box = el("div", "gc-callout");
  box.setAttribute("role", "group");
  box.setAttribute("aria-label", `Selected incident ${ev.evidence_id}`);
  box.dataset.evidenceId = ev.evidence_id;
  setStyles(box, {
    maxWidth: "240px",
    padding: "6px 8px",
    borderRadius: "6px",
    border: `2px solid ${RING_COLORS[theme]}`,
    background: "var(--bg, #ffffff)",
    color: "var(--fg, #1a1d23)",
    boxShadow: "0 4px 14px rgba(0,0,0,0.25)",
    font: "12px/1.35 system-ui, sans-serif",
  });

  const header = el("div", "gc-callout__header");
  setStyles(header, { display: "flex", alignItems: "center", gap: "6px" });
  const id = el("strong", "gc-callout__id", ev.evidence_id);
  const badge = el("span", "gc-callout__badge", EVIDENCE_LABELS[ev.kind]);
  setStyles(badge, {
    padding: "0 6px",
    borderRadius: "999px",
    border: `1px ${EXPECTED_KINDS.has(ev.kind) ? "dashed" : "solid"} ${EVIDENCE_COLORS[ev.kind]}`,
    fontSize: "11px",
  });
  const close = el("button", "gc-callout__close", "×");
  close.type = "button";
  close.setAttribute("aria-label", `Clear selection ${ev.evidence_id}`);
  setStyles(close, {
    marginLeft: "auto",
    border: "0",
    background: "none",
    color: "inherit",
    cursor: "pointer",
    fontSize: "16px",
    lineHeight: "1",
    padding: "0 2px",
  });
  close.addEventListener("click", (e) => {
    e.stopPropagation();
    onClose();
  });
  header.append(id, badge, close);

  const summary = el("p", "gc-callout__summary", ev.summary);
  setStyles(summary, { margin: "4px 0 0" });
  box.append(header, summary);
  if (ev.route_id) {
    const route = el("div", "gc-callout__route", `Route ${ev.route_id}`);
    setStyles(route, { marginTop: "2px", opacity: "0.75" });
    box.append(route);
  }
  return box;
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
  const markersRef = useRef(new Map<string, MarkerEntry>());
  const calloutRef = useRef<{ marker: Marker; key: string } | null>(null);
  const fittedRef = useRef(false);

  const setBasemap = useCallback((next: BasemapStatus) => {
    basemapRef.current = next;
    setBasemapState(next);
  }, []);

  const overlayOpts = () => {
    const p = latest.current;
    return { activeCorridor: p.corridor, frame: p.frame, selectedId: p.selectedId };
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

  const clearMarkers = () => {
    for (const entry of markersRef.current.values()) entry.marker.remove();
    markersRef.current.clear();
    calloutRef.current?.marker.remove();
    calloutRef.current = null;
  };

  // Create the map once; data/selection/mode changes update it in place.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    if (!hasWebGL()) {
      setStatus("webgl-unavailable");
      return;
    }

    const p = latest.current;
    const bbox = validBbox(p.staticPayload?.bbox);
    let map: MapLibreMap;
    try {
      map = new MapLibreMap({
        container,
        style:
          p.mode === "live"
            ? OPENFREEMAP_STYLES[p.theme]
            : createBareStyle(p.staticPayload, p.theme, overlayOpts()),
        ...(bbox ? { bounds: bbox, fitBoundsOptions: { padding: 32 } } : { center: PHILLY_CENTER, zoom: 12 }),
      });
    } catch (err) {
      console.warn("MapLibre could not start", err);
      setStatus("webgl-unavailable");
      return;
    }
    fittedRef.current = !!bbox;
    mapRef.current = map;

    const teardown = () => {
      clearTimer();
      pendingLiveRef.current = null;
      clearMarkers();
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

    map.on("click", EVIDENCE_CIRCLE_LAYER, (e) => {
      const id: unknown = e.features?.[0]?.properties?.evidence_id;
      if (typeof id === "string") latest.current.onSelectEvidence(id);
    });
    map.on("mouseenter", EVIDENCE_CIRCLE_LAYER, () => {
      map.getCanvas().style.cursor = "pointer";
    });
    map.on("mouseleave", EVIDENCE_CIRCLE_LAYER, () => {
      map.getCanvas().style.cursor = "";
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
      updateOverlayData(map, staticPayload, { activeCorridor: corridor, frame, selectedId });
    } catch (err) {
      console.warn("Corridor map data update skipped", err);
    }
  }, [staticPayload, frame, corridor, selectedId]);

  const visibleEvidence = useMemo(() => filterEvidence(frame?.evidence, corridor), [frame, corridor]);

  // HTML markers for "Expected here" / "Announced canceled", plus the selected callout.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || status === "webgl-unavailable") return;
    const onClick = (id: string) => latest.current.onSelectEvidence(id);

    const seen = new Set<string>();
    for (const ev of visibleEvidence) {
      const variant: MarkerVariant | null = EXPECTED_KINDS.has(ev.kind)
        ? "expected"
        : CANCELED_KINDS.has(ev.kind)
          ? "canceled"
          : null;
      if (!variant) continue;
      const coords = resolveEvidenceCoords(ev, staticPayload);
      if (!coords) continue;

      let entry = markersRef.current.get(ev.evidence_id);
      if (entry && entry.variant !== variant) {
        entry.marker.remove();
        entry = undefined;
      }
      if (!entry) {
        entry = createMarkerEntry(variant, onClick);
        entry.marker.setLngLat(coords).addTo(map);
        markersRef.current.set(ev.evidence_id, entry);
      } else {
        entry.marker.setLngLat(coords);
      }
      paintMarkerEntry(entry, ev, ev.evidence_id === selectedId, theme);
      seen.add(ev.evidence_id);
    }
    for (const [id, entry] of markersRef.current) {
      if (!seen.has(id)) {
        entry.marker.remove();
        markersRef.current.delete(id);
      }
    }

    const selected = selectedId ? visibleEvidence.find((ev) => ev.evidence_id === selectedId) : undefined;
    const coords = selected ? resolveEvidenceCoords(selected, staticPayload) : null;
    if (!selected || !coords) {
      calloutRef.current?.marker.remove();
      calloutRef.current = null;
      return;
    }
    const key = `${theme}|${selected.evidence_id}|${selected.kind}|${selected.summary}|${selected.route_id ?? ""}`;
    if (calloutRef.current?.key !== key) {
      calloutRef.current?.marker.remove();
      const element = createCallout(selected, theme, () => latest.current.onSelectEvidence(null));
      const marker = new Marker({ element, anchor: "bottom", offset: [0, -20] });
      marker.getElement().style.zIndex = "4";
      calloutRef.current = { marker: marker.setLngLat(coords).addTo(map), key };
    } else {
      calloutRef.current.marker.setLngLat(coords);
    }
  }, [visibleEvidence, staticPayload, selectedId, theme, status]);

  // Camera: fit the recording's bbox once when geometry first arrives.
  useEffect(() => {
    const map = mapRef.current;
    const bbox = validBbox(staticPayload?.bbox);
    if (!map || !bbox || fittedRef.current) return;
    fittedRef.current = true;
    map.fitBounds(bbox, { padding: 32, duration: 0 });
  }, [staticPayload, status]);

  // Camera: gently fit to the filtered corridor (or back to the whole bbox) when the filter changes.
  const prevCorridorRef = useRef(corridor);
  useEffect(() => {
    if (prevCorridorRef.current === corridor) return;
    prevCorridorRef.current = corridor;
    const map = mapRef.current;
    const payload = latest.current.staticPayload;
    if (!map || !payload) return;
    const bounds = corridor ? corridorBounds(payload, corridor) : validBbox(payload.bbox);
    if (bounds) map.fitBounds(bounds, { padding: 48, maxZoom: 15, duration: prefersReducedMotion() ? 0 : 600 });
  }, [corridor]);

  // Camera: ease to a newly selected incident (not on every tick).
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !selectedId) return;
    const { frame: f, staticPayload: payload } = latest.current;
    const ev = f?.evidence?.find((x) => x.evidence_id === selectedId);
    const coords: LngLat | null = ev ? resolveEvidenceCoords(ev, payload) : null;
    if (coords) map.easeTo({ center: coords, duration: prefersReducedMotion() ? 0 : 500 });
  }, [selectedId]);

  if (status === "webgl-unavailable") {
    return (
      <div className="corridor-map" data-map-status={status} style={{ position: "relative" }}>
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
    <div className="corridor-map" data-map-status={status} data-basemap={basemap} style={{ position: "relative" }}>
      <div ref={containerRef} className="map-canvas" />
      {basemap === "bare-fallback" && (
        <div className="map-basemap-badge" role="status" style={badgeStyle}>
          Basemap fallback: local corridor geometry
        </div>
      )}
      <MapLegend />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Overlays
// ---------------------------------------------------------------------------

const panelBg = "color-mix(in srgb, var(--bg, #ffffff) 88%, transparent)";

const badgeStyle: CSSProperties = {
  position: "absolute",
  top: 8,
  left: 8,
  zIndex: 2,
  padding: "2px 10px",
  borderRadius: 999,
  font: "12px/1.5 system-ui, sans-serif",
  background: panelBg,
  color: "var(--fg, #1a1d23)",
  border: "1px solid var(--muted, #d9dde3)",
  pointerEvents: "none",
};

const swatch = (extra: CSSProperties): CSSProperties => ({
  display: "inline-block",
  width: 12,
  height: 12,
  boxSizing: "border-box",
  flex: "none",
  ...extra,
});

function LegendRow({ icon, label }: { icon: CSSProperties; label: string }) {
  return (
    <li style={{ display: "flex", alignItems: "center", gap: 6 }}>
      <span aria-hidden="true" style={swatch(icon)} />
      {label}
    </li>
  );
}

function MapLegend() {
  return (
    <div
      className="map-legend"
      aria-label="Map legend"
      role="note"
      style={{
        position: "absolute",
        left: 8,
        bottom: 8,
        zIndex: 2,
        padding: "6px 8px",
        borderRadius: 6,
        font: "11px/1.4 system-ui, sans-serif",
        background: panelBg,
        color: "var(--fg, #1a1d23)",
        border: "1px solid var(--muted, #d9dde3)",
        pointerEvents: "none",
      }}
    >
      <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 3 }}>
        <LegendRow icon={{ borderRadius: "50%", border: "2px dashed #64748b" }} label="Expected here (ghost / missing GPS)" />
        <LegendRow
          icon={{
            borderRadius: "50%",
            border: `2px solid ${EVIDENCE_COLORS.canceled}`,
            background: `linear-gradient(45deg, transparent 42%, ${EVIDENCE_COLORS.canceled} 42% 58%, transparent 58%)`,
          }}
          label="Announced canceled"
        />
        <LegendRow
          icon={{
            borderRadius: "50%",
            background: `conic-gradient(${EVIDENCE_COLORS.late} 0 33%, ${EVIDENCE_COLORS.stalled} 0 66%, ${EVIDENCE_COLORS.bunching} 0)`,
          }}
          label="Late / Stalled / Bunched"
        />
        <LegendRow icon={{ borderRadius: "50%", background: PRESSURE_COLORS.normal }} label="Indego dock" />
        <LegendRow icon={{ borderRadius: "50%", background: PRESSURE_COLORS.coincident }} label="Coincident pressure" />
      </ul>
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
      style={{ overflow: "auto", textAlign: "left", alignContent: "start", placeContent: "start", gap: 8 }}
    >
      <strong>Map unavailable</strong>
      <p style={{ margin: 0 }}>
        WebGL isn't available in this browser, so the corridor map can't draw. Corridor coverage and every incident are
        listed below and can still be selected.
      </p>

      <h3 style={{ margin: "8px 0 0", fontSize: "0.9rem" }}>Corridor coverage</h3>
      {corridors.length === 0 ? (
        <p style={{ margin: 0 }}>Corridor geometry not loaded yet.</p>
      ) : (
        <ul style={{ margin: 0, paddingLeft: "1.1rem" }}>
          {corridors.map((c) => (
            <li key={c.corridor_id} aria-current={c.corridor_id === corridor ? "true" : undefined}>
              <span
                aria-hidden="true"
                style={swatch({ background: corridorColor(c.corridor_id), borderRadius: 2, marginRight: 6 })}
              />
              <strong>{c.name}</strong> — routes {c.route_ids.join(", ") || "none"} · {c.stop_ids.length} stops ·{" "}
              {c.station_ids.length} Indego docks
              {c.corridor_id === corridor ? " (filtered)" : ""}
            </li>
          ))}
        </ul>
      )}

      <h3 style={{ margin: "8px 0 0", fontSize: "0.9rem" }}>Incidents ({evidence.length})</h3>
      {evidence.length === 0 ? (
        <p style={{ margin: 0 }}>No incidents in this frame{corridor ? " for this corridor" : ""}.</p>
      ) : (
        <ul style={{ margin: 0, padding: 0, listStyle: "none", display: "grid", gap: 6 }}>
          {evidence.map((ev) => {
            const coords = resolveEvidenceCoords(ev, staticPayload);
            const selected = ev.evidence_id === selectedId;
            const expected = EXPECTED_KINDS.has(ev.kind);
            return (
              <li key={ev.evidence_id} data-evidence-id={ev.evidence_id} data-kind={ev.kind}>
                <button
                  type="button"
                  aria-pressed={selected}
                  onClick={() => onSelectEvidence(selected ? null : ev.evidence_id)}
                  style={{ fontWeight: 600, marginRight: 6 }}
                >
                  {ev.evidence_id}
                </button>
                <span
                  style={{
                    padding: "0 6px",
                    borderRadius: 999,
                    border: `1px ${expected ? "dashed" : "solid"} ${EVIDENCE_COLORS[ev.kind]}`,
                    marginRight: 6,
                  }}
                >
                  {EVIDENCE_LABELS[ev.kind]}
                </span>
                {ev.summary}{" "}
                <small style={{ opacity: 0.75 }}>
                  {coords ? `(${coords[1].toFixed(5)}, ${coords[0].toFixed(5)})` : "(location unknown)"}
                </small>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
