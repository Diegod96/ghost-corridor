import { useEffect, useState } from "react";
import { Link, getRouteApi } from "@tanstack/react-router";
import { CorridorMap } from "./map/CorridorMap";

const route = getRouteApi("/");

const IS_STATIC_DEMO = import.meta.env.VITE_STATIC_DEMO === "true";

type Health = "checking" | "ok" | "down" | "static";

function useApiHealth(): Health {
  const [health, setHealth] = useState<Health>(IS_STATIC_DEMO ? "static" : "checking");
  useEffect(() => {
    if (IS_STATIC_DEMO) return;
    const ctrl = new AbortController();
    fetch("/api/health", { signal: ctrl.signal })
      .then((res) => setHealth(res.ok ? "ok" : "down"))
      .catch(() => {
        if (!ctrl.signal.aborted) setHealth("down");
      });
    return () => ctrl.abort();
  }, []);
  return health;
}

export function App() {
  const { mode } = route.useSearch();
  const health = useApiHealth();

  return (
    <div className="app">
      <header className="app-header">
        <h1>GhostCorridor · PHL</h1>
        <nav className="mode-toggle" aria-label="Data mode">
          <Link to="/" search={{ mode: "replay" }} aria-current={mode === "replay" || IS_STATIC_DEMO ? "page" : undefined}>
            Replay
          </Link>
          {IS_STATIC_DEMO ? (
            <span className="mode-disabled" title="Live feed unavailable in static replay demo" aria-disabled="true">
              Live
            </span>
          ) : (
            <Link to="/" search={{ mode: "live" }} aria-current={mode === "live" ? "page" : undefined}>
              Live
            </Link>
          )}
        </nav>
        <span className="health-badge" data-health={health}>
          {health === "static" ? "Static replay" : `API: ${health}`}
        </span>
      </header>
      <main className="app-main">
        <CorridorMap />
      </main>
    </div>
  );
}
