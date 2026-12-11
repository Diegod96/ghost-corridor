import type { components } from "../api/schema";

type CorridorFrame = components["schemas"]["CorridorFrame"];
type HealthResponse = components["schemas"]["HealthResponse"];
type FeedHealthStatus = components["schemas"]["FeedHealthStatus"];
type EvidenceKind = components["schemas"]["EvidenceRecord"]["kind"];

const ET_ZONE = "America/New_York";

const timeFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: ET_ZONE,
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

/** "HH:MM" in Philadelphia time. Some engines emit "24:xx" for midnight; normalize to "00:xx". */
export function formatEtTime(epochSec: number): string {
  const text = timeFormatter.format(new Date(epochSec * 1000));
  return text.startsWith("24") ? `00${text.slice(2)}` : text;
}

/** "HH:MM ET". */
export function formatEtWithZone(epochSec: number): string {
  return `${formatEtTime(epochSec)} ET`;
}

/** "HH:MM ET · Frame #HHMM". */
export function formatFrameBadge(epochSec: number): string {
  const hhmm = formatEtTime(epochSec);
  return `${hhmm} ET · Frame #${hhmm.replace(":", "")}`;
}

export interface DegradationAlert {
  id: string;
  severity: "warning" | "info";
  text: string;
}

export function buildLiveUpdateAlert(
  frame: CorridorFrame | null,
  health: HealthResponse | null,
  healthUnavailable: boolean,
): DegradationAlert | null {
  const live = health?.live;
  const lastFrame = frame ? ` Showing the last frame from ${formatEtWithZone(frame.as_of)}.` : "";
  if (healthUnavailable) {
    return { id: "live-updates", severity: "warning", text: `Live update status is unavailable.${lastFrame}` };
  }
  if (!live) return null;

  const pollerWarning = {
    starting: "",
    healthy: "",
    stalled: "Live updates have stalled.",
    failing: "The live poller has failed repeatedly.",
    stopped: "The live poller has stopped.",
  }[live.poller_status];
  // /state and /health may land on different ticks. Age the frame the viewer actually sees.
  const isStale = frame && live.frame_as_of !== null && live.frame_age_s !== null && (
    frame.as_of === live.frame_as_of
      ? live.frame_status === "stale"
      : live.frame_age_s + live.frame_as_of - frame.as_of >= live.stale_after_s
  );
  if (isStale) {
    return {
      id: "live-updates",
      severity: "warning",
      text: `Live data is stale.${pollerWarning ? ` ${pollerWarning}` : ""}${lastFrame}`,
    };
  }
  return pollerWarning ? { id: "live-updates", severity: "warning", text: `${pollerWarning}${lastFrame}` } : null;
}

const SEPTA_FEEDS = ["vehicles", "trip_updates"] as const;
const INDEGO_FEED = "station_status";

function isDegraded(feed: FeedHealthStatus | undefined): boolean {
  if (!feed) return false;
  // `ok` defaults to false alongside status "unknown" before the first poll, so only trust it once a status is known.
  return feed.status === "degraded" || (feed.status !== "unknown" && feed.ok === false);
}

function feedTimestamp(feed: FeedHealthStatus | undefined): number | null {
  if (!feed) return null;
  return feed.last_header_ts ?? feed.last_completed_at ?? null;
}

function formatFeedTime(ts: number | null): string {
  return ts === null ? "unknown time" : formatEtWithZone(ts);
}

export function buildDegradationAlerts(
  frame: CorridorFrame | null,
  health: HealthResponse | null,
): DegradationAlert[] {
  const alerts: DegradationAlert[] = [];
  const feeds: Record<string, FeedHealthStatus> = frame?.feed_health ?? health?.feeds ?? {};

  const degradedSepta = SEPTA_FEEDS.map((key) => feeds[key]).filter(isDegraded);
  const septaHealthy = SEPTA_FEEDS.every((key) => feeds[key]?.status === "healthy");
  const indego = feeds[INDEGO_FEED];
  const indegoDegraded = isDegraded(indego);
  const indegoHealthy = indego?.status === "healthy";

  if (degradedSepta.length > 0) {
    const timestamps = degradedSepta.map(feedTimestamp).filter((ts): ts is number => ts !== null);
    const latest = timestamps.length > 0 ? Math.max(...timestamps) : null;
    alerts.push({
      id: "septa-degraded",
      severity: "warning",
      text:
        `SEPTA positions last updated ${formatFeedTime(latest)}. Ghost detection paused.` +
        (indegoHealthy ? " Indego current." : ""),
    });
  }

  if (indegoDegraded) {
    alerts.push({
      id: "indego-degraded",
      severity: "warning",
      text:
        `Indego station feed last updated ${formatFeedTime(feedTimestamp(indego))}. Dock forecasts paused.` +
        (septaHealthy ? " SEPTA current." : ""),
    });
  }

  const staticMatch = frame?.gate_status?.static_match;
  if (frame ? staticMatch === "schedule_mismatch" : Boolean(health?.schedule_mismatch)) {
    alerts.push({
      id: "schedule-mismatch",
      severity: "warning",
      text: "SEPTA schedule mismatch detected. Ghost detection paused until schedule reload.",
    });
  } else if (staticMatch === "no_assigned_vehicles") {
    alerts.push({
      id: "no-assigned-vehicles",
      severity: "info",
      text: "No assigned SEPTA trips reporting. Ghost detection paused.",
    });
  }

  if (frame && (!frame.core_ready || !frame.linkage_ready)) {
    alerts.push({
      id: frame.core_ready ? "linkage-warmup" : "core-warmup",
      severity: "info",
      text: !frame.core_ready
        ? "Warming up history window (< 15 min elapsed). Core detectors stabilizing."
        : "Linkage window warming up (< 30 min elapsed). Coincident bus-dock checks pending.",
    });
  }

  return alerts;
}

export interface EvidenceKindMeta {
  label: string;
  category: "ghost" | "canceled" | "delay" | "dock" | "linkage";
}

export const EVIDENCE_KIND_META: Record<EvidenceKind, EvidenceKindMeta> = {
  suspected_ghost: { label: "Expected here · Suspected ghost", category: "ghost" },
  prediction_available_gps_missing: {
    label: "Expected here · Prediction only (GPS missing)",
    category: "ghost",
  },
  canceled: { label: "Announced canceled", category: "canceled" },
  late_block_start: { label: "Late block start", category: "delay" },
  late: { label: "Late (>10m)", category: "delay" },
  stalled: { label: "Stalled vehicle", category: "delay" },
  bunching: { label: "Headway bunching", category: "delay" },
  dock_starvation: { label: "Indego dock starvation", category: "dock" },
  dock_overflow: { label: "Indego dock overflow", category: "dock" },
  coincident_pressure: { label: "Coincident pressure", category: "linkage" },
};
