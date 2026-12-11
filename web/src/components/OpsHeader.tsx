import { useEffect, useMemo, useRef, useState } from "react";
import type { components } from "../api/schema";
import { buildDegradationAlerts, buildLiveUpdateAlert, formatFrameBadge } from "../lib/time";

type CorridorFrame = components["schemas"]["CorridorFrame"];
type HealthResponse = components["schemas"]["HealthResponse"];
type StaticCorridorGeometry = components["schemas"]["StaticCorridorGeometry"];

export interface OpsHeaderProps {
  mode: "replay" | "live";
  isStaticDemo: boolean;
  frame: CorridorFrame | null;
  health: HealthResponse | null;
  liveHealthUnavailable: boolean;
  corridors: StaticCorridorGeometry[];
  activeCorridor: string | null;
  shareUrl: string;
  recordingLabel?: string | null;
  isLoadingFrame?: boolean;
  onModeChange: (mode: "replay" | "live") => void;
  onCorridorChange: (corridorId: string | null) => void;
}

function copyWithExecCommand(text: string): boolean {
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  }
  document.body.removeChild(textarea);
  return copied;
}

async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Clipboard API can reject (permissions, insecure context); fall through.
    }
  }
  return copyWithExecCommand(text);
}

export function OpsHeader({
  mode,
  isStaticDemo,
  frame,
  health,
  liveHealthUnavailable,
  corridors,
  activeCorridor,
  shareUrl,
  recordingLabel,
  isLoadingFrame = false,
  onModeChange,
  onCorridorChange,
}: OpsHeaderProps) {
  const [copied, setCopied] = useState(false);
  const resetTimer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (resetTimer.current !== null) window.clearTimeout(resetTimer.current);
    },
    [],
  );

  const alerts = useMemo(() => {
    const liveAlert = mode === "live" ? buildLiveUpdateAlert(frame, health, liveHealthUnavailable) : null;
    return liveAlert ? [liveAlert] : buildDegradationAlerts(frame, mode === "live" ? health : null);
  }, [mode, frame, health, liveHealthUnavailable]);

  const handleCopy = async () => {
    const ok = await copyText(shareUrl);
    if (!ok) return;
    setCopied(true);
    if (resetTimer.current !== null) window.clearTimeout(resetTimer.current);
    resetTimer.current = window.setTimeout(() => setCopied(false), 2000);
  };

  const frameLabel = frame ? formatFrameBadge(frame.as_of) : isLoadingFrame ? "Loading frame..." : "Awaiting frame...";

  return (
    <div className="ops-header">
      <header className="ops-header-bar">
        <div className="ops-brand">
          <h1>GhostCorridor · PHL</h1>
          {mode === "replay" && recordingLabel ? <span className="ops-recording-label">{recordingLabel}</span> : null}
          <a
            className="ops-repo-link"
            href="https://github.com/Diegod96/ghost-corridor"
            target="_blank"
            rel="noopener noreferrer"
            aria-label="View GhostCorridor source on GitHub"
          >
            <svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
              <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z" />
            </svg>
            GitHub
          </a>
        </div>

        <div className="mode-toggle" role="group" aria-label="Operating mode">
          <button type="button" aria-pressed={mode === "replay"} onClick={() => onModeChange("replay")}>
            Replay
          </button>
          {isStaticDemo ? (
            <button type="button" disabled aria-disabled="true" title="Live feed unavailable in static replay demo">
              Live
            </button>
          ) : (
            <button type="button" aria-pressed={mode === "live"} onClick={() => onModeChange("live")}>
              Live
            </button>
          )}
        </div>

        <div className="ops-frame-badge" aria-live="polite" aria-busy={isLoadingFrame} data-loading={isLoadingFrame || undefined}>
          {frameLabel}
        </div>

        <select
          className="ops-corridor-filter"
          aria-label="Filter by corridor"
          value={activeCorridor ?? ""}
          onChange={(event) => onCorridorChange(event.target.value === "" ? null : event.target.value)}
        >
          <option value="">All corridors</option>
          {corridors.map((c) => (
            <option key={c.corridor_id} value={c.corridor_id}>
              {`${c.name} (${c.route_ids.join(", ")})`}
            </option>
          ))}
        </select>

        <div className="ops-share">
          <input
            className="ops-share-url"
            type="text"
            readOnly
            value={shareUrl}
            title={shareUrl}
            aria-label="Shareable link"
            onFocus={(event) => event.currentTarget.select()}
          />
          <button type="button" onClick={() => void handleCopy()} aria-live="polite">
            {copied ? "Copied!" : "Copy link"}
          </button>
        </div>
      </header>

      {alerts.length > 0 ? (
        <div className="ops-alerts">
          {alerts.map((alert) => (
            <div
              key={alert.id}
              className="ops-alert"
              role={alert.severity === "warning" ? "alert" : "status"}
              data-alert-severity={alert.severity}
            >
              {alert.text}
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}
