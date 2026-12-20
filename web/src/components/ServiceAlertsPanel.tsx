import { useEffect, useId, useState } from "react";
import type { ServiceAlert } from "../api/client";
import { formatEtDate, formatEtWithZone } from "../lib/time";
import { corridorColor } from "../map/colors";
import { Icon } from "./Icon";

interface ServiceAlertsPanelProps {
  alerts: ServiceAlert[];
  activeCorridor: string | null;
  corridorNames: Record<string, string>;
  referenceTime: number | null;
  alertsAsOf: number | null;
}

const SEVERITY_LABELS: Record<string, string> = {
  severe: "Severe",
  warning: "Warning",
  info: "Info",
};
const SEVERITY_RANK: Record<string, number> = { severe: 0, warning: 1, info: 2 };
const NARROW_QUERY = "(max-width: 800px), (max-height: 760px)";

function useNarrowLayout(): boolean {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia(NARROW_QUERY).matches
      : false,
  );
  useEffect(() => {
    const query = window.matchMedia?.(NARROW_QUERY);
    if (!query) return;
    const update = () => setNarrow(query.matches);
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  return narrow;
}

function effectLabel(effect: string): string {
  const text = effect.replaceAll("_", " ").toLowerCase();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function safeAlertUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function alertUntil(endsAt: number, referenceTime: number | null): string {
  const endDate = formatEtDate(endsAt);
  const sameDay = referenceTime !== null && formatEtDate(referenceTime) === endDate;
  return sameDay
    ? `Until ${formatEtWithZone(endsAt)}`
    : `Until ${endDate}, ${formatEtWithZone(endsAt)}`;
}

export function ServiceAlertsPanel({
  alerts,
  activeCorridor,
  corridorNames,
  referenceTime,
  alertsAsOf,
}: ServiceAlertsPanelProps) {
  const narrow = useNarrowLayout();
  const [expanded, setExpanded] = useState(!narrow);
  const listId = useId();
  useEffect(() => {
    setExpanded(!narrow);
  }, [narrow]);

  if (!alerts.length) return null;
  const visible = activeCorridor
    ? alerts.filter((alert) => (alert.corridor_ids ?? []).includes(activeCorridor))
    : alerts;
  if (!visible.length) return null;
  const sortedVisible = [...visible].sort(
    (a, b) =>
      (SEVERITY_RANK[a.severity ?? "warning"] ?? 9) -
      (SEVERITY_RANK[b.severity ?? "warning"] ?? 9),
  );
  const top = sortedVisible[0];
  const topSeverity = top.severity ?? "warning";
  const topLabel = SEVERITY_LABELS[topSeverity] ?? topSeverity;

  return (
    <section
      className="service-alerts-panel"
      aria-label="Service alerts"
      data-expanded={expanded}
    >
      <header className="service-alerts-header">
        <h2>
          <button
            type="button"
            className="service-alerts-toggle"
            aria-expanded={expanded}
            aria-controls={listId}
            onClick={() => setExpanded((value) => !value)}
          >
            <Icon name="alert" size={16} />
            <span className="service-alerts-heading">SEPTA service alerts</span>
            <span className="service-alert-count">{visible.length}</span>
            <span className="sr-only">
              {visible.length === 1 ? " active alert" : " active alerts"}
            </span>
            {!expanded && (
              <span className="service-alerts-preview">{topLabel} · {top.header}</span>
            )}
            {expanded && alertsAsOf !== null && (
              <span className="service-alerts-asof">as of {formatEtWithZone(alertsAsOf)}</span>
            )}
            <span className="service-alerts-chevron" aria-hidden="true">
              <Icon name="down" size={15} />
            </span>
          </button>
        </h2>
      </header>
      <div id={listId} className="service-alerts-body" hidden={!expanded}>
        <ul className="service-alert-list" tabIndex={0} aria-label="Active service alerts">
          {sortedVisible.map((alert) => {
            const severity = alert.severity ?? "warning";
            const url = safeAlertUrl(alert.url);
            const corridorIds = alert.corridor_ids ?? [];
            const routeIds = alert.route_ids ?? [];
            return (
              <li
                key={alert.alert_id}
                className="service-alert"
                data-severity={severity}
                data-alert-id={alert.alert_id}
              >
                <div className="service-alert-title">
                  <strong>{alert.header}</strong>
                  <span className="service-alert-severity">
                    {SEVERITY_LABELS[severity] ?? severity}
                  </span>
                </div>
                {alert.description && (
                  <p className="service-alert-description">{alert.description}</p>
                )}
                <div className="service-alert-meta">
                  <span>{effectLabel(alert.effect)}</span>
                  {corridorIds.map((corridorId) => (
                    <span key={corridorId} className="service-alert-corridor">
                      <i style={{ background: corridorColor(corridorId) }} />
                      {corridorNames[corridorId] ?? corridorId}
                    </span>
                  ))}
                  {routeIds.length > 0 && (
                    <span>Route{routeIds.length > 1 ? "s" : ""} {routeIds.join(", ")}</span>
                  )}
                  {alert.ends_at != null && (
                    <span>{alertUntil(alert.ends_at, referenceTime)}</span>
                  )}
                  {url && (
                    <a
                      href={url}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-label={`${alert.header} SEPTA details (opens in new tab)`}
                    >
                      SEPTA details
                    </a>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      </div>
    </section>
  );
}
