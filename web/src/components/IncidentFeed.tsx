import { useEffect, useMemo, useRef } from "react";
import type { components } from "../api/schema";
import { EVIDENCE_KIND_META } from "../lib/time";

type CorridorFrame = components["schemas"]["CorridorFrame"];
type EvidenceRecord = components["schemas"]["EvidenceRecord"];

export interface IncidentFeedProps {
  frame: CorridorFrame | null;
  activeCorridor: string | null;
  selectedId: string | null;
  corridorNames: Record<string, string>;
  onSelectEvidence: (evidenceId: string | null) => void;
  onSelectCorridor: (corridorId: string | null) => void;
}

function associativeNote(ev: EvidenceRecord): string {
  if (/^dock availability/i.test(ev.summary)) {
    return "Associated with service gap — dock availability fell during the same service gap";
  }
  return "Associated with service gap — bike availability fell during the same service gap";
}

function isAssociative(ev: EvidenceRecord): boolean {
  return ev.kind === "coincident_pressure" || ev.relationship === "associated_with";
}

function formatMetric(value: number, unit: string | null | undefined): string {
  const rounded = Number.isInteger(value) ? String(value) : value.toFixed(1);
  return unit ? `${rounded} ${unit}` : rounded;
}

export function IncidentFeed({
  frame,
  activeCorridor,
  selectedId,
  corridorNames,
  onSelectEvidence,
  onSelectCorridor,
}: IncidentFeedProps) {
  const cardRefs = useRef(new Map<string, HTMLLIElement>());

  const incidents = useMemo(() => {
    const evidence = frame?.evidence ?? [];
    return activeCorridor ? evidence.filter((ev) => ev.corridor_id === activeCorridor) : evidence;
  }, [frame, activeCorridor]);

  useEffect(() => {
    if (!selectedId) return;
    cardRefs.current.get(selectedId)?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [selectedId, incidents]);

  const corridorName = (id: string) => corridorNames[id] ?? id;

  return (
    <section className="incident-feed" aria-label="Incident feed">
      <header className="incident-feed-header">
        <h2>Incidents ({incidents.length})</h2>
        {activeCorridor ? (
          <span className="incident-filter-pill">
            {corridorName(activeCorridor)}
            <button type="button" aria-label="Clear corridor filter" onClick={() => onSelectCorridor(null)}>
              ×
            </button>
          </span>
        ) : null}
      </header>

      {incidents.length === 0 ? (
        <p className="incident-empty" role="status">
          {frame === null
            ? "Awaiting frame..."
            : activeCorridor
              ? `No active incidents on ${corridorName(activeCorridor)}.`
              : "No active incidents in this frame."}
        </p>
      ) : (
        <ul className="incident-list">
          {incidents.map((ev) => {
            const meta = EVIDENCE_KIND_META[ev.kind];
            const isSelected = ev.evidence_id === selectedId;
            const toggle = () => onSelectEvidence(isSelected ? null : ev.evidence_id);
            return (
              <li
                key={ev.evidence_id}
                ref={(node) => {
                  if (node) cardRefs.current.set(ev.evidence_id, node);
                  else cardRefs.current.delete(ev.evidence_id);
                }}
                className="incident-card"
                data-selected={isSelected || undefined}
                data-category={meta.category}
                data-severity={ev.severity}
                onClick={toggle}
              >
                <div className="incident-card-head">
                  <span className="incident-kind" data-category={meta.category} title={meta.label}>
                    {meta.label}
                  </span>
                  <span className="incident-severity" data-severity={ev.severity}>
                    {ev.severity}
                  </span>
                  <button
                    type="button"
                    className="evidence-chip"
                    data-evidence-id={ev.evidence_id}
                    aria-pressed={isSelected}
                    onClick={(event) => {
                      event.stopPropagation();
                      toggle();
                    }}
                  >
                    {ev.evidence_id}
                  </button>
                </div>

                <p className="incident-summary">{ev.summary}</p>

                {isAssociative(ev) ? (
                  <p className="incident-associative" data-relationship="associated_with">
                    <span className="incident-relationship-badge">associated_with</span> {associativeNote(ev)}
                  </p>
                ) : null}

                <div className="incident-meta">
                  <span className="incident-chip" data-chip="corridor">
                    {corridorName(ev.corridor_id)}
                  </span>
                  {ev.route_id ? <span className="incident-chip">Route {ev.route_id}</span> : null}
                  {ev.trip_id ? <span className="incident-chip">Trip {ev.trip_id}</span> : null}
                  {ev.stop_id ? <span className="incident-chip">Stop {ev.stop_id}</span> : null}
                  {ev.station_id ? <span className="incident-chip">Station {ev.station_id}</span> : null}
                  {ev.metric_value !== null && ev.metric_value !== undefined ? (
                    <span className="incident-chip" data-chip="metric">
                      {formatMetric(ev.metric_value, ev.metric_unit)}
                    </span>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
