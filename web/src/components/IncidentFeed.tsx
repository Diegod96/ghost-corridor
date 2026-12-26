import { useEffect, useRef, type RefObject } from "react";
import type { CorridorFrame, EvidenceKind, EvidenceRecord, StaticPayload } from "../api/client";
import { EVIDENCE_KIND_META } from "../lib/time";
import { resolveEvidenceCoords } from "../map/bareStyle";
import { corridorColor } from "../map/colors";
import { Icon } from "./Icon";

interface IncidentFeedProps {
  frame: CorridorFrame | null;
  frameUnavailable?: boolean;
  staticPayload?: StaticPayload | null;
  activeCorridor: string | null;
  selectedId: string | null;
  corridorNames: Record<string, string>;
  onSelectEvidence: (evidenceId: string | null) => void;
  onSelectCorridor: (corridorId: string | null) => void;
  kind: EvidenceKind | "";
  onKindChange: (kind: EvidenceKind | "") => void;
  pendingCitation: RefObject<string | null>;
  hidden: boolean;
}

function IncidentDetails({ ev }: { ev: EvidenceRecord }) {
  const metric = ev.metric_value;
  return (
    <span className="incident-details">
      {ev.relationship === "associated_with" && <span>Associated with a service gap. Cause unconfirmed.</span>}
      {ev.trip_id && <span>Trip {ev.trip_id}</span>}
      {ev.stop_id && <span>Stop {ev.stop_id}</span>}
      {ev.station_id && <span>Station {ev.station_id}</span>}
      {metric != null && <span>{Number.isInteger(metric) ? metric : metric.toFixed(1)} {ev.metric_unit}</span>}
      <code>{ev.evidence_id}</code>
    </span>
  );
}

export function IncidentFeed({
  frame, frameUnavailable, staticPayload = null, activeCorridor, selectedId, corridorNames, onSelectEvidence, onSelectCorridor, kind, onKindChange, pendingCitation, hidden,
}: IncidentFeedProps) {
  const list = useRef<HTMLUListElement>(null);
  const selection = useRef<HTMLButtonElement>(null);
  const scoped = (frame?.evidence ?? []).filter((ev) => !activeCorridor || ev.corridor_id === activeCorridor);
  const incidents = kind ? scoped.filter((ev) => ev.kind === kind) : scoped;
  const selected = incidents.find((ev) => ev.evidence_id === selectedId);
  const unmapped = new Set(incidents.filter((ev) => !resolveEvidenceCoords(ev, staticPayload)));

  useEffect(() => {
    if (hidden) return;
    if (selection.current) {
      if (pendingCitation.current === selectedId) {
        selection.current.focus({ preventScroll: true });
        pendingCitation.current = null;
      }
      selection.current.scrollIntoView({ block: "nearest" });
    } else if (list.current) list.current.scrollTop = 0;
  }, [selectedId, selected?.evidence_id, activeCorridor, kind, hidden, pendingCitation]);

  return (
    <section className="incident-feed" aria-label="Incident feed" hidden={hidden}>
      <header className="incident-feed-header">
        <div>
          <h2>Incidents {frame && <span>{incidents.length}</span>}</h2>
          {kind && <small>Type filter applies to this list only</small>}
          {unmapped.size > 0 && <small>{unmapped.size} without a map location</small>}
        </div>
        <label className="kind-filter" data-filtered={!!kind}>
          <Icon name="filter" size={16} />
          <span>{kind ? EVIDENCE_KIND_META[kind].label : "Filter"}</span>
          <Icon name="down" size={15} />
          <select id="incident-filter" aria-label="Filter by incident type" value={kind} onChange={(e) => onKindChange(e.target.value as EvidenceKind | "")}>
            <option value="">All incident types</option>
            {Object.entries(EVIDENCE_KIND_META).map(([value, { label }]) => (
              <option key={value} value={value}>{label} ({scoped.filter((ev) => ev.kind === value).length})</option>
            ))}
          </select>
        </label>
      </header>
      {activeCorridor && (
        <button className="clear-filter" aria-label="Clear corridor filter" onClick={() => onSelectCorridor(null)}>
          {corridorNames[activeCorridor] ?? activeCorridor} <Icon name="close" size={15} />
        </button>
      )}
      {frame && selectedId && !selected && (
        <button className="clear-filter" onClick={() => onSelectEvidence(null)}>
          Selection outside this view · Clear <Icon name="close" size={15} />
        </button>
      )}
      {!incidents.length ? (
        <p className="incident-empty" role="status">
          {!frame ? (frameUnavailable ? "Frame unavailable." : "Awaiting frame…") : kind ? "No incidents match this filter." : "No active incidents in this view."}
        </p>
      ) : (
        <ul className="incident-list" ref={list}>
          {incidents.map((ev) => {
            const meta = EVIDENCE_KIND_META[ev.kind];
            const isSelected = ev === selected;
            return (
              <li key={ev.evidence_id}>
                <button className="incident-card" ref={isSelected ? selection : undefined}
                  data-category={meta.category} data-evidence-id={ev.evidence_id} aria-pressed={isSelected}
                  onClick={() => onSelectEvidence(isSelected ? null : ev.evidence_id)}>
                  <span className="incident-icon"><Icon name={meta.category === "dock" ? "bike" : "bus"} size={23} /></span>
                  <span className="incident-body">
                    <span className="incident-title">
                      <strong>{meta.label}</strong>
                      <span className="incident-severity" data-severity={ev.severity}>{ev.severity}</span>
                    </span>
                    <span className="incident-summary">{ev.summary}</span>
                    <span className="incident-corridor">
                      <i style={{ background: corridorColor(ev.corridor_id) }} />
                      {corridorNames[ev.corridor_id] ?? (ev.corridor_id === "citywide" ? "Citywide" : ev.corridor_id)}
                      {unmapped.has(ev) && " · No map location"}
                    </span>
                    {isSelected && <IncidentDetails ev={ev} />}
                  </span>
                  <Icon name={isSelected ? "down" : "next"} size={16} />
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
