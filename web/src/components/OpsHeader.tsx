import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { fetchRecordingsIndex, type RecordingManifest, type RecordingSummary, type CorridorFrame, type HealthResponse } from "../api/client";
import { Icon } from "./Icon";
import { buildDegradationAlerts, buildLiveUpdateAlert, formatEtWithZone, formatEtDate } from "../lib/time";

export interface OpsHeaderProps {
  mode: "replay" | "live";
  isStaticDemo: boolean;
  frame: CorridorFrame | null;
  health: HealthResponse | null;
  liveHealthUnavailable: boolean;
  recordings: RecordingSummary[];
  manifest: RecordingManifest | null;
  shareUrl: string;
  onModeChange: (mode: "replay" | "live") => void;
  onRecordingChange: (id: string) => void;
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

async function copyText(text: string, current: () => boolean): Promise<boolean> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Clipboard API can reject (permissions, insecure context); fall through.
    }
  }
  return current() && copyWithExecCommand(text);
}

export function OpsHeader({
  mode,
  isStaticDemo,
  frame,
  health,
  liveHealthUnavailable,
  manifest,
  recordings,
  shareUrl,
  onModeChange,
  onRecordingChange,
}: OpsHeaderProps) {
  const [manualCopy, setManualCopy] = useState(false);
  const [copied, setCopied] = useState(false);
  const resetTimer = useRef<number | null>(null);

  const copyAttempt = useRef(0);
  useLayoutEffect(() => {
    setManualCopy(false);
    setCopied(false);
    return () => {
      copyAttempt.current++;
      if (resetTimer.current !== null) window.clearTimeout(resetTimer.current);
    };
  }, [shareUrl]);

  const alerts = useMemo(() => {
    const liveAlert = mode === "live" ? buildLiveUpdateAlert(frame, health, liveHealthUnavailable) : null;
    const degradation = buildDegradationAlerts(frame, mode === "live" ? health : null);
    return liveAlert ? [liveAlert, ...degradation] : degradation;
  }, [mode, frame, health, liveHealthUnavailable]);

  const handleCopy = async () => {
    const attempt = ++copyAttempt.current;
    const current = () => attempt === copyAttempt.current;
    if (resetTimer.current !== null) window.clearTimeout(resetTimer.current);
    setCopied(false);
    setManualCopy(false);
    const ok = await copyText(shareUrl, current);
    if (!current()) return;
    setManualCopy(!ok);
    if (!ok) return;
    setCopied(true);
    resetTimer.current = window.setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="ops-header">
      <header className="ops-header-bar">
        <div className="ops-brand">
          <svg aria-hidden="true" viewBox="0 0 62 24" width="62" height="24">
            <path d="M10 12h31" stroke="var(--blue)" strokeWidth="4" />
            <circle cx="10" cy="12" r="9" fill="var(--blue)" />
            <circle cx="50" cy="12" r="10" fill="none" stroke="var(--amber)" strokeWidth="3" strokeDasharray="5 3" />
          </svg>
          <div><h1>GhostCorridor</h1><span>Philadelphia</span></div>
        </div>
        <div className="mode-toggle" role="group" aria-label="Operating mode">
          <button aria-pressed={mode === "replay"} onClick={() => onModeChange("replay")}>Replay</button>
          <button aria-pressed={mode === "live"} disabled={isStaticDemo} onClick={() => onModeChange("live")}
            title={isStaticDemo ? "Live feed unavailable in static replay demo" : undefined}>Live</button>
        </div>
        {mode === "replay" ? (
          <RecordingPicker manifest={manifest} recordings={recordings} onChange={onRecordingChange} />
        ) : (
          <div className="live-time" aria-live="polite">
            {frame ? `${formatEtWithZone(frame.as_of)} · ${formatEtDate(frame.as_of)}` : "Awaiting live data…"}
          </div>
        )}
        <div className="ops-share">
          <button onClick={() => void handleCopy()} aria-label={copied ? "Copied!" : "Copy link"}>
            <Icon name={copied ? "check" : "link"} />
            <span>{copied ? "Copied!" : "Copy link"}</span>
          </button>
          <span className="sr-only" role="status">{copied ? "Link copied" : ""}</span>
          {manualCopy && (
            <input autoFocus readOnly aria-label="Shareable link" value={shareUrl}
              onFocus={(event) => event.currentTarget.select()} onBlur={() => setManualCopy(false)} />
          )}
          <a
            className="ops-repo-link"
            href="https://github.com/Diegod96/ghost-corridor"
            target="_blank"
            rel="noopener noreferrer"
            aria-label="View GhostCorridor source on GitHub"
          >
            <svg width="21" height="21" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
              <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z" />
            </svg>
          </a>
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

function recordingType(label: string) {
  if (/\(Schedule-Seeded\)$/i.test(label)) return "Seeded demo";
  if (/\(Observed\)$/i.test(label)) return "Observed recording";
  return label;
}

function RecordingPicker({ manifest, recordings, onChange }: {
  manifest: RecordingManifest | null;
  recordings: RecordingSummary[];
  onChange: (id: string) => void;
}) {
  const [choices, setChoices] = useState<RecordingSummary[]>([]);
  const [error, setError] = useState(false);
  const menu = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const options = recordings.length ? recordings : choices;

  // Opening a pinned URL never depends on the catalog. Load it on demand for switching.
  const loadChoices = async () => {
    setError(false);
    try {
      setChoices((await fetchRecordingsIndex()).recordings);
    } catch {
      setError(true);
    }
  };

  return (
    <div className="recording-picker">
      <button ref={trigger} className="recording-trigger" popoverTarget="recordings"
        aria-label={`Switch recording, ${manifest ? recordingType(manifest.label) : "Replay"}`}
        onClick={() => { if (!options.length && !menu.current?.matches(":popover-open")) void loadChoices(); }}>
        <strong>{manifest ? recordingType(manifest.label) : "Recordings"}</strong>
        <Icon name="down" size={16} />
        {manifest && <span>{formatEtDate(manifest.first_selectable_as_of)}</span>}
      </button>
      <div ref={menu} popover="auto" id="recordings" className="recording-menu">
        <h2>Replay recordings</h2>
        {error ? <button onClick={() => void loadChoices()}>Could not load recordings. Retry</button>
          : !options.length && <p role="status">Loading recordings…</p>}
        {options.map(({ recording_id: id, label }) => (
          <button key={id} aria-pressed={manifest?.recording_id === id}
            onClick={() => {
              menu.current?.hidePopover();
              trigger.current?.focus();
              onChange(id);
            }}>
            <strong>{recordingType(label)}</strong>
            <span>{label}</span>
            {recordingType(label) === "Seeded demo" && <span>Scripted incidents on real schedules</span>}
            {recordingType(label) === "Observed recording" && <span>Recorded SEPTA and Indego feeds</span>}
            {manifest?.recording_id === id && <Icon name="check" />}
          </button>
        ))}
      </div>
    </div>
  );
}
