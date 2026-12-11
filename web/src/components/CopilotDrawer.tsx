import { useMemo } from "react";
import type { components } from "../api/schema";
import { formatEtWithZone } from "../lib/time";

type CorridorFrame = components["schemas"]["CorridorFrame"];
type ShiftBrief = components["schemas"]["ShiftBrief"];
type StaticCorridorGeometry = components["schemas"]["StaticCorridorGeometry"];

export interface CopilotDrawerProps {
  mode: "replay" | "live";
  frame: CorridorFrame | null;
  corridors: StaticCorridorGeometry[];
  activeCorridor: string | null;
  selectedEvidenceId: string | null;
  brief: ShiftBrief | null;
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

/** Plain-language hint for the API's known brief failures; the raw message stays visible. */
function errorHint(message: string): string | null {
  if (/410|frame_expired/i.test(message)) return "That frame has aged out of the live ring buffer. Request a brief for the current frame.";
  if (/live_mode_disabled/i.test(message) || /\b400\b/.test(message)) return "Live briefs are disabled on this server. Switch to Replay.";
  if (/frame_id/i.test(message)) return "The brief's frame no longer matches. Refresh for the current frame.";
  return null;
}

export function CopilotDrawer({
  mode,
  frame,
  corridors,
  activeCorridor,
  selectedEvidenceId,
  brief,
  briefLoading,
  briefError,
  briefCorridorId,
  onBriefCorridorChange,
  onRequestBrief,
  onSelectEvidence,
  onJumpToFrame,
}: CopilotDrawerProps) {
  const options = useMemo(() => corridorOptions(corridors, frame), [corridors, frame]);
  const corridorName = (id: string) =>
    options.find((o) => o.id === id)?.label ?? corridors.find((c) => c.corridor_id === id)?.name ?? id;

  const actionLabel = mode === "replay" ? "Open handoff brief" : "Generate Brief";
  const isPinnedElsewhere = brief !== null && frame !== null && brief.frame_id !== frame.frame_id;
  const hint = briefError ? errorHint(briefError) : null;

  const handleCitation = (evidenceId: string) => {
    const jumpAsOf = brief && isPinnedElsewhere && mode === "replay" ? brief.as_of : undefined;
    onSelectEvidence(evidenceId, jumpAsOf);
  };

  return (
    <aside className="copilot-drawer" aria-label="Copilot">
      <header className="copilot-header">
        <h2>Copilot</h2>
        <select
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
        <button
          type="button"
          className="copilot-primary"
          disabled={briefLoading || frame === null}
          aria-busy={briefLoading}
          onClick={onRequestBrief}
        >
          {actionLabel}
        </button>
      </header>

      {briefError ? (
        <div className="copilot-error" role="alert">
          <strong>Brief unavailable.</strong> {hint ?? briefError}
          {hint ? <span className="copilot-error-detail"> ({briefError})</span> : null}
        </div>
      ) : null}

      {briefLoading ? (
        <p className="copilot-loading" role="status">
          Building brief…
        </p>
      ) : null}

      {brief ? (
        <article className="copilot-brief">
          <div className="copilot-pinned" data-pinned-elsewhere={isPinnedElsewhere || undefined}>
            <span className="copilot-pinned-time">Frame at {formatEtWithZone(brief.as_of)}</span>
            <span className="copilot-pinned-frame">{brief.frame_id}</span>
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
                Pinned to earlier/other frame: brief at {formatEtWithZone(brief.as_of)}, viewing{" "}
                {formatEtWithZone(frame.as_of)}.
              </span>
              {onJumpToFrame ? (
                <button type="button" onClick={() => onJumpToFrame(brief.as_of)}>
                  Jump to pinned frame
                </button>
              ) : null}
              <button type="button" disabled={briefLoading} onClick={onRequestBrief}>
                Refresh for current frame
              </button>
            </div>
          ) : null}

          <h3 className="copilot-headline">{brief.headline}</h3>
          <p className="copilot-summary">{brief.summary}</p>

          {brief.actions && brief.actions.length > 0 ? (
            <>
              <h4>Recommended actions</h4>
              <ul className="copilot-actions">
                {brief.actions.map((action, index) => (
                  <li key={index}>{action}</li>
                ))}
              </ul>
            </>
          ) : null}

          {brief.evidence_ids && brief.evidence_ids.length > 0 ? (
            <div className="copilot-citations" role="group" aria-label="Cited evidence">
              {brief.evidence_ids.map((eid) => (
                <button
                  key={eid}
                  type="button"
                  className="evidence-chip"
                  data-evidence-id={eid}
                  aria-pressed={eid === selectedEvidenceId}
                  onClick={() => handleCitation(eid)}
                >
                  {eid}
                </button>
              ))}
            </div>
          ) : null}
        </article>
      ) : !briefLoading && !briefError ? (
        <p className="copilot-empty">
          {frame === null ? "Awaiting frame..." : `Select a corridor and press "${actionLabel}".`}
        </p>
      ) : null}
    </aside>
  );
}
