import { CORRIDOR_COLORS, CORRIDOR_FALLBACK_COLOR } from "./colors";
import type { ExpressionSpecification, GeoJSONSource, LayerSpecification, Map } from "maplibre-gl";
import type { CorridorFrame, EvidenceRecord, StaticPayload } from "../api/client";

// maplibre-gl doesn't re-export the style-spec types, so derive it from setStyle.
export type StyleSpecification = Exclude<Parameters<Map["setStyle"]>[0], string | null>;
export type MapTheme = "light" | "dark";

// Minimal GeoJSON shapes (the global `GeoJSON` namespace isn't resolvable under pnpm's strict layout).
export type FeatureProperties = Record<string, string | number | boolean | null>;
export type Geometry = { type: "Point"; coordinates: number[] } | { type: "LineString"; coordinates: number[][] };
export interface Feature {
  type: "Feature";
  properties: FeatureProperties;
  geometry: Geometry;
}
export interface FeatureCollection {
  type: "FeatureCollection";
  features: Feature[];
}
type LngLat = [number, number];

export type StationPressure = "starvation" | "overflow" | "coincident" | "normal";

export const PRESSURE_COLORS: Record<StationPressure, string> = {
  normal: "#22b9c8",
  starvation: "#dc2626",
  overflow: "#4f46e5",
  coincident: "#ea580c",
};

const PALETTE = {
  dark: { bg: "#101722", casing: "#080c13", stop: "#f1f5ff", stroke: "#11161d" },
  light: { bg: "#edf2f8", casing: "#ffffff", stop: "#334166", stroke: "#ffffff" },
} as const;

export const SOURCE_IDS = {
  corridors: "gc-corridors",
  stops: "gc-stops",
  stations: "gc-stations",
} as const;

export interface OverlayOptions {
  activeCorridor?: string | null;
  frame?: CorridorFrame | null;
}

// ---------------------------------------------------------------------------
// GeoJSON builders (all geometry comes from the StaticPayload; nothing hardcoded)
// ---------------------------------------------------------------------------

const empty = (): FeatureCollection => ({ type: "FeatureCollection", features: [] });

function isFiniteNumber(n: unknown): n is number {
  return typeof n === "number" && Number.isFinite(n);
}

function toLngLat(coord: number[] | undefined): LngLat | null {
  if (!coord || !isFiniteNumber(coord[0]) || !isFiniteNumber(coord[1])) return null;
  return [coord[0], coord[1]];
}

/** Evidence visible under the corridor filter (all evidence when no filter). */
export function filterEvidence(evidence: EvidenceRecord[] | null | undefined, activeCorridor?: string | null): EvidenceRecord[] {
  const list = evidence ?? [];
  return activeCorridor ? list.filter((ev) => ev.corridor_id === activeCorridor) : list;
}

export function buildCorridorsGeoJson(staticPayload: StaticPayload | null, activeCorridor?: string | null): FeatureCollection {
  if (!staticPayload) return empty();
  return {
    type: "FeatureCollection",
    features: staticPayload.corridors.map((c) => ({
      type: "Feature",
      properties: {
        corridor_id: c.corridor_id,
        name: c.name,
        route_ids: c.route_ids.join(", "),
        active: !activeCorridor || activeCorridor === c.corridor_id,
      },
      geometry: { type: "LineString", coordinates: c.coordinates },
    })),
  };
}

function activeMembers(staticPayload: StaticPayload, activeCorridor: string | null | undefined, key: "stop_ids" | "station_ids") {
  const corridor = activeCorridor ? staticPayload.corridors.find((c) => c.corridor_id === activeCorridor) : undefined;
  return new Set(corridor?.[key] ?? []);
}

export function buildStopsGeoJson(staticPayload: StaticPayload | null, activeCorridor?: string | null): FeatureCollection {
  if (!staticPayload) return empty();
  const members = activeMembers(staticPayload, activeCorridor, "stop_ids");
  return {
    type: "FeatureCollection",
    features: staticPayload.stops.map((s) => ({
      type: "Feature",
      properties: {
        stop_id: s.stop_id,
        stop_name: s.stop_name,
        active: !activeCorridor || members.has(s.stop_id) || (s.corridor_ids ?? []).includes(activeCorridor),
      },
      geometry: { type: "Point", coordinates: [s.lon, s.lat] },
    })),
  };
}

export function stationPressureMap(frame: CorridorFrame | null | undefined): globalThis.Map<string, StationPressure> {
  const rank: Record<StationPressure, number> = { normal: 0, overflow: 1, starvation: 2, coincident: 3 };
  const out = new globalThis.Map<string, StationPressure>();
  for (const ev of frame?.evidence ?? []) {
    if (!ev.station_id) continue;
    const p: StationPressure | null =
      ev.kind === "coincident_pressure"
        ? "coincident"
        : ev.kind === "dock_starvation"
          ? "starvation"
          : ev.kind === "dock_overflow"
            ? "overflow"
            : null;
    if (!p) continue;
    const prev = out.get(ev.station_id) ?? "normal";
    if (rank[p] > rank[prev]) out.set(ev.station_id, p);
  }
  return out;
}

export function buildStationsGeoJson(
  staticPayload: StaticPayload | null,
  frame: CorridorFrame | null,
  activeCorridor?: string | null,
): FeatureCollection {
  if (!staticPayload) return empty();
  const members = activeMembers(staticPayload, activeCorridor, "station_ids");
  const pressure = stationPressureMap(frame);
  return {
    type: "FeatureCollection",
    features: staticPayload.stations.map((s) => ({
      type: "Feature",
      properties: {
        station_id: s.station_id,
        name: s.name,
        capacity: s.capacity,
        active: !activeCorridor || members.has(s.station_id) || (s.corridor_ids ?? []).includes(activeCorridor),
        pressure: pressure.get(s.station_id) ?? "normal",
      },
      geometry: { type: "Point", coordinates: [s.lon, s.lat] },
    })),
  };
}

/** Where to draw an incident: its own lon/lat, else its stop, station, or corridor midpoint. */
export function resolveEvidenceCoords(ev: EvidenceRecord, staticPayload: StaticPayload | null): LngLat | null {
  if (isFiniteNumber(ev.lon) && isFiniteNumber(ev.lat)) return [ev.lon, ev.lat];
  if (!staticPayload) return null;
  if (ev.stop_id) {
    const stop = staticPayload.stops.find((s) => s.stop_id === ev.stop_id);
    if (stop) return [stop.lon, stop.lat];
  }
  if (ev.station_id) {
    const st = staticPayload.stations.find((s) => s.station_id === ev.station_id);
    if (st) return [st.lon, st.lat];
  }
  const corridor = staticPayload.corridors.find((c) => c.corridor_id === ev.corridor_id);
  if (corridor && corridor.coordinates.length > 0) {
    return toLngLat(corridor.coordinates[Math.floor(corridor.coordinates.length / 2)]);
  }
  return null;
}

/** [west, south, east, north] around the visible corridor lines, or null. */
export function corridorBounds(staticPayload: StaticPayload | null, corridorId: string | null): [number, number, number, number] | null {
  const lines = staticPayload?.corridors.filter((c) => !corridorId || c.corridor_id === corridorId) ?? [];
  let w = Infinity;
  let s = Infinity;
  let e = -Infinity;
  let n = -Infinity;
  for (const coord of lines.flatMap((line) => line.coordinates)) {
    const ll = toLngLat(coord);
    if (!ll) continue;
    w = Math.min(w, ll[0]);
    e = Math.max(e, ll[0]);
    s = Math.min(s, ll[1]);
    n = Math.max(n, ll[1]);
  }
  return Number.isFinite(w) ? [w, s, e, n] : null;
}

// ---------------------------------------------------------------------------
// Style
// ---------------------------------------------------------------------------

function overlayData(staticPayload: StaticPayload | null, opts: OverlayOptions = {}) {
  const frame = opts.frame ?? null;
  const active = opts.activeCorridor ?? null;
  return {
    [SOURCE_IDS.corridors]: buildCorridorsGeoJson(staticPayload, active),
    [SOURCE_IDS.stops]: buildStopsGeoJson(staticPayload, active),
    [SOURCE_IDS.stations]: buildStationsGeoJson(staticPayload, frame, active),
  };
}

const isActive: ExpressionSpecification = ["==", ["get", "active"], true];
function matchColor(prop: string, colors: Record<string, string>, fallback: string): ExpressionSpecification {
  return ["match", ["get", prop], ...Object.entries(colors).flat(), fallback] as unknown as ExpressionSpecification;
}

const zoomWidth = (lo: number, hi: number): ExpressionSpecification => ["interpolate", ["linear"], ["zoom"], 11, lo, 16, hi];

function overlayLayers(theme: MapTheme): LayerSpecification[] {
  const p = PALETTE[theme];
  return [
    {
      id: "gc-corridors-casing",
      type: "line",
      source: SOURCE_IDS.corridors,
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": p.casing,
        "line-width": zoomWidth(6, 13),
        "line-opacity": ["case", isActive, 0.85, 0.25],
      },
    },
    {
      id: "gc-corridors-line",
      type: "line",
      source: SOURCE_IDS.corridors,
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": matchColor("corridor_id", CORRIDOR_COLORS, CORRIDOR_FALLBACK_COLOR),
        "line-width": zoomWidth(4, 9),
        "line-opacity": ["case", isActive, 1, 0.25],
      },
    },
    {
      id: "gc-stops-circle",
      type: "circle",
      source: SOURCE_IDS.stops,
      paint: {
        "circle-radius": zoomWidth(1, 4),
        "circle-color": p.stop,
        "circle-opacity": ["case", isActive, 0.8, 0.2],
        "circle-stroke-width": 0.5,
        "circle-stroke-color": p.stroke,
        "circle-stroke-opacity": ["case", isActive, 0.8, 0.2],
      },
    },
    {
      id: "gc-stations-circle",
      type: "circle",
      source: SOURCE_IDS.stations,
      paint: {
        "circle-radius": zoomWidth(1.5, 5),
        "circle-color": matchColor("pressure", PRESSURE_COLORS, PRESSURE_COLORS.normal),
        "circle-opacity": ["case", isActive, 0.72, 0.13],
        "circle-stroke-width": 0.8,
        "circle-stroke-color": p.stroke,
        "circle-stroke-opacity": ["case", isActive, 1, 0.25],
        "circle-pitch-alignment": "map",
      },
    },
  ];
}

/**
 * Fully local style: inline GeoJSON from the StaticPayload, no glyphs, sprite,
 * text layers or tiles, so rendering it makes zero network requests.
 */
export function createBareStyle(staticPayload: StaticPayload | null, theme: MapTheme, opts: OverlayOptions = {}): StyleSpecification {
  const data = overlayData(staticPayload, opts);
  return {
    version: 8,
    sources: Object.fromEntries(
      Object.entries(data).map(([id, fc]) => [id, { type: "geojson", data: fc }]),
    ) as StyleSpecification["sources"],
    layers: [
      { id: "gc-bg", type: "background", paint: { "background-color": PALETTE[theme].bg } },
      ...overlayLayers(theme),
    ],
  };
}

/** Add (or refresh) the gc-* sources and layers on top of any loaded basemap style. */
export function attachOverlayLayers(map: Map, staticPayload: StaticPayload | null, theme: MapTheme, opts: OverlayOptions = {}): void {
  const data = overlayData(staticPayload, opts);
  for (const [id, fc] of Object.entries(data)) {
    const src = map.getSource<GeoJSONSource>(id);
    if (src) void src.setData(fc);
    else map.addSource(id, { type: "geojson", data: fc });
  }
  for (const layer of overlayLayers(theme)) {
    if (!map.getLayer(layer.id)) map.addLayer(layer);
  }
}

/** Push fresh data into existing gc-* sources (no-op for sources the current style lacks). */
export function updateOverlayData(map: Map, staticPayload: StaticPayload | null, opts: OverlayOptions = {}): void {
  const data = overlayData(staticPayload, opts);
  for (const [id, fc] of Object.entries(data)) {
    void map.getSource<GeoJSONSource>(id)?.setData(fc);
  }
}
