import { useEffect, useRef, useState } from "react";
import { GPUInitializationError, Map, setWorkerUrl } from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import workerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url";
import { createBareStyle } from "./bareStyle";

setWorkerUrl(workerUrl);

type MapStatus = "loading" | "loaded" | "webgl-unavailable";

const CENTER_CITY: [number, number] = [-75.1652, 39.9526];

export function CorridorMap() {
  const containerRef = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<MapStatus>("loading");

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    let map: Map;
    try {
      map = new Map({ container, style: createBareStyle(), center: CENTER_CITY, zoom: 13 });
    } catch (err) {
      console.warn("MapLibre could not start", err);
      setStatus("webgl-unavailable");
      return;
    }

    map.on("load", () => setStatus("loaded"));
    map.on("error", ({ error }) => {
      if (error instanceof GPUInitializationError) setStatus("webgl-unavailable");
    });
    return () => map.remove();
  }, []);

  return (
    <div className="corridor-map" data-map-status={status}>
      {status === "webgl-unavailable" ? (
        <div className="map-fallback" role="status">
          <strong>Map unavailable</strong>
          <p>This browser couldn't start WebGL, so the corridor map can't render.</p>
        </div>
      ) : (
        <div ref={containerRef} className="map-canvas" />
      )}
    </div>
  );
}
