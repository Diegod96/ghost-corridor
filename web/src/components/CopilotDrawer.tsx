import { useEffect, useMemo, useRef } from "react";
import type { components } from "../api/schema";
import { Icon } from "./Icon";
import { ServiceAlertItem } from "./ServiceAlertsPanel";
import { EVIDENCE_KIND_META, formatEtWithZone } from "../lib/time";

type CorridorFrame = components["schemas"]["CorridorFrame"];
type ShiftBrief = components["schemas"]["ShiftBrief"];
type StaticCorridorGeometry = components["schemas"]["StaticCorridorGeometry"];

export interface CopilotDrawerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  briefFrame: CorridorFrame | null;
  frameLoading: boolean;
  mode: "replay" | "live";
  frame: CorridorFrame | null;
  corridors: StaticCorridorGeometry[];
  stations?: components["schemas"]["StaticStation"][];
  activeCorridor: string | null;
  selectedEvidenceId: string | null;
  brief: ShiftBrief | null;
  /** The SEPTA alert feed was down, or its status unknown, when this brief was requested. */
  alertsUnconfirmed: boolean;
  briefLoading: boolean;
  briefError: string | null;
  briefCorridorId: string;
  onBriefCorridorChange: (corridorId: string) => void;
  onRequestBrief: () => void;
  onSelectEvidence: (evidenceId: string, asOf?: number) => void;
  onJumpToFrame?: (asOf: number) => void;
}

interface CorridorOption {
  id: string;
  label: string;
}

/** Corridors the brief can target: the frame's exported corridors when known, otherwise the static list. */
function corridorOptions(corridors: StaticCorridorGeometry[], frame: CorridorFrame | null): CorridorOption[] {
  const names = new Map(corridors.map((c) => [c.corridor_id, c.name]));
  const frameIds = frame?.corridor_ids ?? [];
  const ids = frameIds.length > 0 ? frameIds : corridors.map((c) => c.corridor_id);
  return ids.map((id) => ({ id, label: names.get(id) ?? id }));
}

/** Plain-language hint for the API's known brief failures; retain diagnostics on demand. */
function errorHint(message: string, mode: CopilotDrawerProps["mode"]): string | null {
  if (/\b410\b|frame_expired/i.test(message)) return mode === "replay"
    ? "No saved brief is available for this frame. Choose another time or recording."
    : "This frame has expired. Request a brief for the current frame.";
  if (mode === "live" && /live_mode_disabled/i.test(message)) return "Live briefs are disabled on this server. Switch to Replay.";
  if (/frame_id/i.test(message)) return "The brief's frame no longer matches. Refresh for the current frame.";
  return null;
}

export function CopilotDrawer({
  open,
  onOpenChange,
  briefFrame,
  frameLoading,
  mode,
  frame,
  corridors,
  stations = [],
  activeCorridor,
  selectedEvidenceId,
  brief,
  alertsUnconfirmed,
  briefLoading,
  briefError,
  briefCorridorId,
  onBriefCorridorChange,
  onRequestBrief,
  onSelectEvidence,
  onJumpToFrame,
}: CopilotDrawerProps) {
  const options = useMemo(() => corridorOptions(corridors, frame), [corridors, frame]);
  const corridorNames = useMemo(() => Object.fromEntries(corridors.map((c) => [c.corridor_id, c.name])), [corridors]);
  const corridorName = (id: string) => corridorNames[id] ?? id;

  const routes = corridors.find((c) => c.corridor_id === briefCorridorId)?.route_ids;

  const back = useRef<HTMLButtonElement>(null);
  const requestButton = useRef<HTMLButtonElement>(null);
  const article = useRef<HTMLElement>(null);
  useEffect(() => {
    if (open) back.current?.focus({ preventScroll: true });
  }, [open]);
  useEffect(() => {
    if (article.current) article.current.scrollTop = 0;
  }, [brief]);

  const actionLabel = mode === "replay" ? "Open handoff brief" : "Generate Brief";
  const isPinnedElsewhere = brief !== null && frame !== null && brief.frame_id !== frame.frame_id;
  const hint = briefError ? errorHint(briefError, mode) : null;

  // Replace only complete station references in template prose. Preserve IDs in evidence.
  const readable = (text: string) => brief?.source !== "template" ? text :
    text.replace(/\bstation ([\w-]+)/gi, (match, id) => stations.find((s) => s.station_id === id)?.name || match);
  const summary = brief?.source === "template"
    ? brief.summary.replace(/^\d+ evidence items? active on .+? at \d{2}:\d{2} ET\. /, "")
    : brief?.summary;

  const handleCitation = (evidenceId: string) => {
    const jumpAsOf = mode === "replay" ? brief?.as_of : undefined;
    onSelectEvidence(evidenceId, jumpAsOf);
  };

  return (
    <aside className="copilot-drawer" aria-label="Copilot">
      <header className="copilot-header">
        <div className="brief-title">
          {open ? (
            <button ref={back} className="brief-back" onClick={() => {
              onOpenChange(false);
              requestAnimationFrame(() => requestButton.current?.focus());
            }}><Icon name="previous" /> Incidents</button>
          ) : <h2><Icon name="brief" size={21} /> Handoff brief</h2>}
          {brief && !open && (
            <button className="brief-pin" onClick={() => onOpenChange(true)}>
              <Icon name="pin" size={15} /> View pinned brief · {formatEtWithZone(brief.as_of)}
            </button>
          )}
        </div>
        <div className="brief-picker">
          <select
            id="brief-corridor"
            className="copilot-corridor"
            aria-label="Brief corridor"
            value={briefCorridorId}
            onChange={(event) => onBriefCorridorChange(event.target.value)}
          >
            {options.length === 0 ? <option value="">No corridors</option> : null}
            {options.map((o) => (
              <option key={o.id} value={o.id}>
                {o.label}
                {o.id === activeCorridor ? " (filtered)" : ""}
              </option>
            ))}
          </select>
          {!!routes?.length && (
            <span aria-hidden="true">Route{routes.length > 1 ? "s" : ""} {routes.join(", ")} <Icon name="down" size={15} /></span>
          )}
        </div>
        <button
          type="button"
          ref={requestButton}
          className="copilot-primary"
          disabled={briefLoading || frameLoading || frame === null}
          aria-busy={briefLoading}
          onClick={onRequestBrief}
        >
          {actionLabel}
        </button>
      </header>

      {open && briefError ? (
        <div className="copilot-error" role="alert">
          <strong>Brief unavailable.</strong> {hint ?? "Try requesting the brief again."}
          <details><summary>Technical details</summary>{briefError}</details>
        </div>
      ) : null}

      {open && briefLoading ? (
        <p className="copilot-loading" role="status">
          Building brief…
        </p>
      ) : null}

      {open && brief ? (
        <article ref={article} className="copilot-brief" tabIndex={0} aria-label="Handoff brief">
          <div className="copilot-pinned" data-pinned-elsewhere={isPinnedElsewhere || undefined}>
            <span className="copilot-pinned-time"><Icon name="pin" size={15} /> Pinned at {formatEtWithZone(brief.as_of)}</span>
            <span className="copilot-pinned-corridor">{corridorName(brief.corridor_id)}</span>
            <span className="copilot-source" data-source={brief.source}>
              {brief.source === "llm"
                ? `AI Brief · ${brief.provider ?? "unknown"}/${brief.model ?? "unknown"}`
                : "Deterministic template"}
            </span>
          </div>

          {isPinnedElsewhere && frame ? (
            <div className="copilot-stale" role="status">
              <span>
                This brief is pinned to {formatEtWithZone(brief.as_of)}. Now viewing{" "}
                {formatEtWithZone(frame.as_of)}.
              </span>
              {onJumpToFrame ? (
                <button type="button" onClick={() => onJumpToFrame(brief.as_of)}>
                  Jump to pinned frame
                </button>
              ) : null}
              <button type="button" disabled={briefLoading || frameLoading} onClick={onRequestBrief}>
                Refresh for current frame
              </button>
            </div>
          ) : null}

          <h3 className="copilot-headline">{brief.headline}</h3>
          <p className="copilot-summary">{readable(summary ?? "")}</p>

          {brief.actions && brief.actions.length > 0 ? (
            <>
              <h4>Recommended actions</h4>
              <ul className="copilot-actions">
                {brief.actions.map((action, index) => (
                  <li key={index}>{readable(action)}</li>
                ))}
              </ul>
            </>
          ) : null}

          {brief.evidence_ids && brief.evidence_ids.length > 0 ? (
            <div className="copilot-citations" role="group" aria-label="Cited evidence">
              <h4>Cited evidence</h4>
              {isPinnedElsewhere && mode === "live" && <p>These citations refer to a previous live frame.</p>}
              {brief.evidence_ids.map((eid) => {
                const evidence = briefFrame?.evidence?.find((ev) => ev.evidence_id === eid);
                return (
                  <button key={eid} className="evidence-chip" data-evidence-id={eid}
                    disabled={isPinnedElsewhere && mode === "live"}
                    aria-pressed={!isPinnedElsewhere && eid === selectedEvidenceId} onClick={() => handleCitation(eid)}>
                    {evidence && <strong>{EVIDENCE_KIND_META[evidence.kind].label}</strong>}
                    <code>{eid}</code>
                  </button>
                );
              })}
            </div>
          ) : null}
          {alertsUnconfirmed || brief.service_alerts?.length ? (
            <section className="copilot-alerts" aria-label="SEPTA-reported alerts">
              <h4>SEPTA-reported alerts</h4>
              {alertsUnconfirmed && (
                <p role="status">
                  Could not confirm SEPTA's alert feed was current, so alerts may be missing or out of date.
                </p>
              )}
              {brief.service_alerts?.length ? (
                <>
                  <p>Copied from SEPTA's alert feed. These are not detector evidence.</p>
                  <ul>
                    {brief.service_alerts.map((alert) => (
                      <ServiceAlertItem key={alert.alert_id} alert={alert} corridorNames={corridorNames}
                        referenceTime={brief.as_of} />
                    ))}
                  </ul>
                </>
              ) : null}
            </section>
          ) : null}
          <code className="copilot-pinned-frame">{brief.frame_id}</code>
        </article>
      ) : null}
    </aside>
  );
}
