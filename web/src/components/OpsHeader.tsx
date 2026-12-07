import { useEffect, useMemo, useRef, useState } from "react";
import type { components } from "../api/schema";
import { buildDegradationAlerts, formatFrameBadge } from "../lib/time";

type CorridorFrame = components["schemas"]["CorridorFrame"];
type HealthResponse = components["schemas"]["HealthResponse"];
type StaticCorridorGeometry = components["schemas"]["StaticCorridorGeometry"];

export interface OpsHeaderProps {
  mode: "replay" | "live";
  isStaticDemo: boolean;
  frame: CorridorFrame | null;
  health: HealthResponse | null;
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

  const alerts = useMemo(() => buildDegradationAlerts(frame, health), [frame, health]);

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
