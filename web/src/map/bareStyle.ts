import type { Map } from "maplibre-gl";

// maplibre-gl doesn't re-export the style-spec types, so derive it from setStyle.
export type StyleSpecification = Exclude<Parameters<Map["setStyle"]>[0], string | null>;

type Line = { name: string; kind: "corridor" | "river"; coords: [number, number][] };

// Rough Center City geometry. Inline only: no tiles, glyphs, sprites or text,
// so the map makes zero third-party requests.
const LINES: Line[] = [
  { name: "Market St", kind: "corridor", coords: [[-75.182, 39.9557], [-75.1636, 39.9526], [-75.1424, 39.9499]] },
  { name: "Broad St", kind: "corridor", coords: [[-75.161, 39.964], [-75.1636, 39.9526], [-75.1676, 39.939]] },
  { name: "Schuylkill River", kind: "river", coords: [[-75.185, 39.968], [-75.18, 39.956], [-75.189, 39.943]] },
  { name: "Delaware River", kind: "river", coords: [[-75.137, 39.965], [-75.139, 39.95], [-75.143, 39.935]] },
];

export function createBareStyle(): StyleSpecification {
  return {
    version: 8,
    sources: {
      centerCity: {
        type: "geojson",
        data: {
          type: "FeatureCollection",
          features: LINES.map(({ name, kind, coords }) => ({
            type: "Feature",
            properties: { name, kind },
            geometry: { type: "LineString", coordinates: coords },
          })),
        },
      },
    },
    layers: [
      { id: "background", type: "background", paint: { "background-color": "#14171c" } },
      {
        id: "rivers",
        type: "line",
        source: "centerCity",
        filter: ["==", ["get", "kind"], "river"],
        paint: { "line-color": "#2b4a6b", "line-width": 6 },
      },
      {
        id: "corridors",
        type: "line",
        source: "centerCity",
        filter: ["==", ["get", "kind"], "corridor"],
        paint: { "line-color": "#8a93a3", "line-width": 3 },
      },
    ],
  };
}
