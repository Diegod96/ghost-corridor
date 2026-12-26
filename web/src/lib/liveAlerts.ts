import type { HealthResponse, ServiceAlertsPayload } from "../api/client";

export interface AlertSnapshot {
  payload: ServiceAlertsPayload | null;
  confirmed: boolean;
}

// Pair the responses from one poll. A replay server also returns HTTP 200 for alerts.
export function receiveAlerts(
  previous: AlertSnapshot | null,
  health: HealthResponse | null,
  payload: ServiceAlertsPayload | null,
): AlertSnapshot {
  if (health && health.mode !== "live") return { payload: null, confirmed: false };
  if (!health || !payload || !Number.isSafeInteger(payload.as_of) || !Array.isArray(payload.alerts ?? [])) {
    return { payload: previous?.payload ?? null, confirmed: false };
  }
  // A later health response cannot confirm advisories from a degraded poll.
  const feed = health.feeds?.service_alerts;
  return { payload, confirmed: feed?.status === "healthy" && feed.ok === true };
}

export function liveAlertView(snapshot: AlertSnapshot | null, health: HealthResponse | null, now: number) {
  const payload = snapshot?.payload;
  const asOf = payload?.as_of ?? null;
  const feed = health?.feeds?.service_alerts;
  const expired = asOf !== null && now > asOf + 300;
  const unavailable = health?.mode !== "live" || asOf === null || expired;
  const alerts = unavailable ? [] : (payload?.alerts ?? []).filter((row) =>
    (row.starts_at == null || row.starts_at <= now) && (row.ends_at == null || now < row.ends_at),
  );
  const statusMessage = !snapshot ? "Checking SEPTA alerts…"
    : unavailable ? "Live SEPTA alerts unavailable."
    : !snapshot.confirmed || feed?.status !== "healthy" || !feed.ok ? "SEPTA alerts unconfirmed."
    : undefined;
  // Update at the next boundary even when polls fail or keep returning identical data.
  let nextChange = unavailable ? null : asOf + 301;
  if (nextChange !== null) {
    for (const row of payload?.alerts ?? []) {
      for (const boundary of [row.starts_at, row.ends_at]) {
        if (boundary != null && boundary > now) nextChange = Math.min(nextChange, boundary);
      }
    }
  }
  return { alerts, asOf, statusMessage, nextChange };
}
