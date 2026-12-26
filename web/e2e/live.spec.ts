import { expect } from "@playwright/test";
import type { CorridorFrame, HealthResponse, ShiftBrief, StaticPayload } from "../src/api/client";
import { expectFrameAt, freezeClock, marketGhost, readDemo, recording, test } from "./fixtures";

test("live UI warms up, keeps the last frame on an error, and recovers on the next polls", async ({ page, baseURL }) => {
  const { asOf, corridor, selected } = marketGhost;
  const staticPayload = await readDemo<StaticPayload>(`${recording}/static.json`);
  const recordedFrame = await readDemo<CorridorFrame>(`${recording}/frames/${asOf}.json`);
  const ready = { ...recordedFrame, recording_id: "live", frame_id: `live:${asOf}` } satisfies CorridorFrame;
  const warmup = {
    ...ready,
    as_of: asOf - 60,
    frame_id: `live:${asOf - 60}`,
    core_ready: false,
    linkage_ready: false,
    evidence: [],
  } satisfies CorridorFrame;
  const etag = `"${warmup.frame_id}"`;
  const api = (path: string) => new URL(`/api/${path}`, baseURL).href;
  const responses = {
    waiting: { status: 404, json: { detail: { code: "no_live_frame", message: "No live frame yet" } } },
    warming: { json: warmup, headers: { ETag: etag } },
    failed: { status: 503, json: { detail: { code: "http_503", message: "Synthetic feed outage" } } },
    unchanged: { status: 304, headers: { ETag: etag } },
    recovered: { json: ready, headers: { ETag: `"${ready.frame_id}"` } },
  };
  let stage: keyof typeof responses = "waiting";
  const conditionalRequests: Array<{ stage: string; etag: string | undefined }> = [];
  await page.route(api("static"), (route) => route.fulfill({ json: staticPayload }));
  await page.route(api("service-alerts"), (route) => route.fulfill({ status: 503 }));
  await page.route(api("health"), (route) => {
    const frame = stage === "recovered" ? ready : stage === "waiting" ? null : warmup;
    const health: HealthResponse = {
      status: "ok",
      mode: "live",
      duckdb_version: "test-fixture",
      core_ready: frame?.core_ready ?? false,
      linkage_ready: frame?.linkage_ready ?? false,
      feeds: frame?.feed_health,
      ring_buffer_size: frame ? 1 : 0,
      schedule_mismatch: false,
    };
    return route.fulfill({ json: health });
  });
  await page.route(api("state"), (route) => {
    conditionalRequests.push({ stage, etag: route.request().headers()["if-none-match"] });
    return route.fulfill(responses[stage]);
  });
  await freezeClock(page);
  await page.goto(`/?mode=live&corridor=${corridor}`);

  const waiting = page.getByRole("heading", { name: "Awaiting first live tick" });
  const warming = page.getByRole("status").filter({ hasText: "Warming up history window" });
  const failure = page.getByRole("alert").filter({ hasText: "Synthetic feed outage" });
  const generateBrief = page.getByRole("button", { name: "Generate Brief" });
  const poll = async (next: keyof typeof responses) => {
    stage = next;
    await page.clock.fastForward(15_000);
  };

  await expect(page.getByRole("button", { name: "Live", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(waiting).toBeVisible();
  await expect(generateBrief).toBeDisabled();

  await poll("warming");
  await expect(waiting).toBeHidden();
  await expect(warming).toBeVisible();
  await expectFrameAt(page, warmup.as_of);
  await expect(generateBrief).toBeEnabled();

  await poll("failed");
  await expect(failure).toContainText("Retrying every 15 seconds");
  await expectFrameAt(page, warmup.as_of);

  await poll("unchanged");
  await expect(failure).toBeHidden();
  await expect(warming).toBeVisible();
  await expectFrameAt(page, warmup.as_of);

  await poll("recovered");
  await expect(warming).toBeHidden();
  await expectFrameAt(page, ready.as_of);
  await expect(page.getByRole("region", { name: "Incident feed" }).getByRole("button", { name: /Suspected ghost bus/ })).toBeVisible();
  await page.getByRole("region", { name: "Incident feed" }).getByRole("button", { name: /Suspected ghost bus/ }).click();
  await expect(page).toHaveURL(new RegExp(`selected=${selected}`));
  expect(conditionalRequests).toEqual([
    { stage: "waiting", etag: undefined },
    { stage: "warming", etag: undefined },
    { stage: "failed", etag },
    { stage: "unchanged", etag },
    { stage: "recovered", etag },
  ]);
});

test("live service alerts filter by corridor and stay compact on mobile across themes", async ({ page, baseURL }) => {
  const { asOf, corridor } = marketGhost;
  const staticPayload = await readDemo<StaticPayload>(`${recording}/static.json`);
  const recordedFrame = await readDemo<CorridorFrame>(`${recording}/frames/${asOf}.json`);
  const ready = { ...recordedFrame, recording_id: "live", frame_id: `live:${asOf}` } satisfies CorridorFrame;
  const api = (path: string) => new URL(`/api/${path}`, baseURL).href;
  const alerts = {
    as_of: asOf,
    alerts: [
      {
        alert_id: "alert-market",
        corridor_ids: [corridor],
        route_ids: ["21"],
        effect: "DETOUR",
        cause: "CONSTRUCTION",
        severity: "warning",
        header: "Route 21 detour",
        description: "Use Market St while Chestnut St is closed.",
        url: "https://example.test/alerts/market",
        starts_at: asOf - 60,
        ends_at: asOf + 3600,
      },
      {
        alert_id: "alert-broad",
        corridor_ids: ["broad"],
        route_ids: ["4"],
        effect: "SIGNIFICANT_DELAYS",
        cause: "ACCIDENT",
        severity: "severe",
        header: "Route 4 severe delays",
        description: "Expect longer waits on Broad Street.",
        url: null,
        starts_at: asOf - 60,
        ends_at: null,
      },
    ],
  };
  await page.route(api("static"), (route) => route.fulfill({ json: staticPayload }));
  await page.route(api("health"), (route) =>
    route.fulfill({
      json: {
        status: "ok",
        mode: "live",
        duckdb_version: "test-fixture",
        core_ready: true,
        linkage_ready: true,
        feeds: { ...ready.feed_health, service_alerts: { status: "healthy", ok: true } },
        ring_buffer_size: 1,
        schedule_mismatch: false,
      } satisfies HealthResponse,
    }),
  );
  await page.route(api("state"), (route) =>
    route.fulfill({ json: ready, headers: { ETag: `"${ready.frame_id}"` } }),
  );
  await page.route(api("service-alerts"), (route) => route.fulfill({ json: alerts }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await freezeClock(page);
  await page.goto(`/?mode=live&corridor=${corridor}`);

  const panel = page.getByRole("region", { name: "Service alerts" });
  const feed = page.getByRole("region", { name: "Incident feed" });
  await expect(panel).toHaveAttribute("data-expanded", "true");
  await expect(panel.getByText("Route 21 detour", { exact: true })).toBeVisible();
  await expect(panel.locator('[data-alert-id="alert-market"] .service-alert-meta')).toContainText(
    "Route 21",
  );
  await expect(
    panel.getByRole("link", { name: /Route 21 detour SEPTA details \(opens in new tab\)/ }),
  ).toHaveAttribute("href", "https://example.test/alerts/market");
  await expect(panel.locator('[data-alert-id="alert-market"]')).toContainText("Until 09:42 ET");
  await expect(panel.getByText("Route 4 severe delays")).toHaveCount(0);
  await expect(feed.getByRole("button", { name: /Suspected ghost bus/ })).toBeVisible();

  const corridorFilter = page.getByRole("combobox", { name: "Filter by corridor" });
  await corridorFilter.selectOption("");
  await expect(panel.getByText("Route 21 detour", { exact: true })).toBeVisible();
  await expect(panel.getByText("Route 4 severe delays", { exact: true })).toBeVisible();
  await expect(panel.locator(".service-alert-count")).toHaveText("2");
  await corridorFilter.selectOption("spruce-pine");
  await expect(panel).toHaveCount(0);
  await corridorFilter.selectOption("");

  await page.setViewportSize({ width: 1366, height: 650 });
  await expect(panel).toHaveAttribute("data-expanded", "false");
  const shortDesktopIncidentBox = await page.locator(".incident-list").boundingBox();
  expect(shortDesktopIncidentBox?.height ?? 0).toBeGreaterThan(250);

  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(panel).toHaveAttribute("data-expanded", "false");
    const preview = panel.locator(".service-alerts-preview");
    await expect(preview).toHaveText("Severe · Route 4 severe delays");
    await expect(preview).toBeInViewport();
    await expect(panel.locator(".service-alert-list")).toBeHidden();
    await expect(feed.getByRole("button").first()).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  }

  const briefButton = page.getByRole("button", { name: "Generate Brief" });
  const expectBriefButtonUncovered = async () => {
    const uncovered = await briefButton.evaluate((button) => {
      const rect = button.getBoundingClientRect();
      return [rect.left + 8, rect.left + rect.width / 2].every((x) => {
        const hit = document.elementFromPoint(x, rect.top + rect.height / 2);
        return hit !== null && (hit === button || button.contains(hit));
      });
    });
    expect(uncovered).toBe(true);
  };

  await page.setViewportSize({ width: 375, height: 667 });
  await expect(panel).toHaveAttribute("data-expanded", "false");
  const collapsedIncidentBox = await page.locator(".incident-list").boundingBox();
  expect(collapsedIncidentBox?.height ?? 0).toBeGreaterThan(100);
  await panel.getByRole("button", { name: /SEPTA service alerts/ }).click();
  await expect(panel).toHaveAttribute("data-expanded", "true");
  const alertList = panel.locator(".service-alert-list");
  await expect(alertList).toBeVisible();
  await expect(panel.getByText("Route 21 detour", { exact: true })).toBeInViewport();
  await alertList.focus();
  await expect(alertList).toBeFocused();
  await expect(panel.locator(".service-alert").first()).toBeInViewport();
  await expectBriefButtonUncovered();

  await page.setViewportSize({ width: 375, height: 553 });
  await page.goto("/?mode=live");
  await expect(panel).toHaveAttribute("data-expanded", "false");
  await panel.getByRole("button", { name: /SEPTA service alerts/ }).click();
  await expect(panel).toHaveAttribute("data-expanded", "true");
  const lastAlert = panel.locator(".service-alert").last();
  await lastAlert.scrollIntoViewIfNeeded();
  await expect(lastAlert).toBeInViewport();
  for (const row of [feed.getByRole("button").first(), feed.getByRole("button").last()]) {
    await row.scrollIntoViewIfNeeded();
    await expect(row).toBeInViewport();
  }
  await expectBriefButtonUncovered();
});

test("a live brief lists SEPTA-reported alerts apart from its cited evidence", async ({ page, baseURL }) => {
  const { asOf, corridor, selected } = marketGhost;
  const staticPayload = await readDemo<StaticPayload>(`${recording}/static.json`);
  const recordedFrame = await readDemo<CorridorFrame>(`${recording}/frames/${asOf}.json`);
  const recordedBrief = await readDemo<ShiftBrief>(`${recording}/briefs/${asOf}/${corridor}.json`);
  const ready = { ...recordedFrame, recording_id: "live", frame_id: `live:${asOf}` } satisfies CorridorFrame;
  const brief = {
    ...recordedBrief,
    frame_id: ready.frame_id,
    service_alerts: [{
      alert_id: "D20897",
      corridor_ids: [corridor],
      route_ids: ["42"],
      effect: "DETOUR",
      cause: "CONSTRUCTION",
      severity: "warning",
      header: "Construction",
      description: "Discontinue transit stop at 34th & Walnut. Accommodate passengers at 34th & Spruce.",
      url: "https://example.test/alerts",
      starts_at: asOf - 60,
      ends_at: asOf + 3600,
    }],
  } satisfies ShiftBrief;
  const api = (path: string) => new URL(`/api/${path}`, baseURL).href;
  await page.route(api("static"), (route) => route.fulfill({ json: staticPayload }));
  let alertFeed: "healthy" | "degraded" = "healthy";
  await page.route(api("health"), (route) => route.fulfill({
    json: {
      status: "ok",
      mode: "live",
      duckdb_version: "test-fixture",
      core_ready: true,
      linkage_ready: true,
      feeds: { ...ready.feed_health, service_alerts: { status: alertFeed, ok: alertFeed === "healthy" } },
      ring_buffer_size: 1,
      schedule_mismatch: false,
    } satisfies HealthResponse,
  }));
  await page.route(api("service-alerts"), (route) => route.fulfill({ status: 503 }));
  await page.route(api("state"), (route) => route.fulfill({ json: ready }));
  await page.route(api("brief"), (route) => route.fulfill({ json: brief }));
  await freezeClock(page);

  for (const [colorScheme, width, height] of [["light", 1440, 900], ["dark", 1440, 900], ["light", 390, 844], ["dark", 390, 844]] as const) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height });
    await page.goto(`/?mode=live&corridor=${corridor}`);
    await page.getByRole("button", { name: "Generate Brief" }).click();
    const alerts = page.getByRole("region", { name: "SEPTA-reported alerts" });
    await expect(alerts).toContainText("These are not detector evidence.");
    await expect(alerts).toContainText("Discontinue transit stop at 34th & Walnut.");
    await expect(alerts).toContainText("Until 09:42 ET");
    const citations = page.getByRole("group", { name: "Cited evidence" });
    await expect(citations.getByRole("button", { name: selected })).toBeVisible();
    await expect(citations).not.toContainText("D20897");
    await alerts.scrollIntoViewIfNeeded();
    await expect(alerts.getByText("Construction", { exact: true })).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }

  // The API omits the field when there are no alerts.
  delete (brief as ShiftBrief).service_alerts;
  await page.getByRole("button", { name: "Incidents", exact: true }).click();
  await page.getByRole("button", { name: "Generate Brief" }).click();
  await expect(page.getByRole("group", { name: "Cited evidence" })).toBeVisible();
  const alerts = page.getByRole("region", { name: "SEPTA-reported alerts" });
  await expect(alerts).toHaveCount(0);

  // An outage must not read as "no alerts".
  alertFeed = "degraded";
  await page.clock.fastForward(15_000);
  await expect(async () => {
    await page.getByRole("button", { name: "Generate Brief" }).click();
    await expect(alerts).toContainText("alerts may be missing or out of date", { timeout: 500 });
  }).toPass();
  await expect(alerts.getByRole("listitem")).toHaveCount(0);
});

test("live alerts age across failed and frozen polls and reject replay data", async () => {
  const { liveAlertView, receiveAlerts } = await import("../src/lib/liveAlerts");
  const health: HealthResponse = {
    status: "ok", mode: "live", duckdb_version: "test", core_ready: true, linkage_ready: true,
    ring_buffer_size: 1, schedule_mismatch: false, feeds: { service_alerts: { status: "healthy", ok: true } },
  };
  const row = { alert_id: "one", effect: "DETOUR", header: "Detour", severity: "warning" } as const;
  const payload = { as_of: 100, alerts: [{ ...row, ends_at: 115 }, { ...row, alert_id: "two" }] };
  // Health can recover before the next advisory request settles. The retained
  // snapshot still belongs to the degraded poll, even if the next request fails.
  const degraded = receiveAlerts(null, { ...health, feeds: {} }, payload);
  expect(liveAlertView(degraded, health, 100).statusMessage).toContain("unconfirmed");
  const rejected = receiveAlerts(degraded, health, null);
  expect(liveAlertView(rejected, health, 101).statusMessage).toContain("unconfirmed");
  const first = receiveAlerts(rejected, health, payload);
  expect(liveAlertView(first, health, 100)).toMatchObject({ statusMessage: undefined, nextChange: 115 });
  const failed = receiveAlerts(first, health, null);
  expect(liveAlertView(failed, health, 115)).toMatchObject({
    alerts: [{ alert_id: "two" }], statusMessage: "SEPTA alerts unconfirmed.", nextChange: 401,
  });
  const frozen = receiveAlerts(failed, health, payload);
  expect(liveAlertView(frozen, health, 400).alerts).toHaveLength(1);
  expect(liveAlertView(frozen, health, 401).alerts).toEqual([]);
  const fresh = receiveAlerts(frozen, health, { ...payload, as_of: 402 });
  expect(liveAlertView(fresh, health, 402).alerts).toHaveLength(1);
  expect(liveAlertView(fresh, { ...health, feeds: {} }, 402).statusMessage).toContain("unconfirmed");
  const recorded = receiveAlerts(fresh, { ...health, mode: "replay" }, payload);
  expect(liveAlertView(recorded, health, 402).alerts).toEqual([]);
  expect(liveAlertView(receiveAlerts(null, health, null), health, 100).statusMessage).toContain("unavailable");
  expect(liveAlertView(receiveAlerts(null, health, { as_of: 100 }), health, 100).statusMessage).toBeUndefined();
});

test("degraded feed times belong to their own data headers", async () => {
  const { buildDegradationAlerts } = await import("../src/lib/time");
  const frame: CorridorFrame = {
    frame_id: "live:100", recording_id: "live", as_of: 100, core_ready: true, linkage_ready: true,
    feed_health: {
      vehicles: { status: "healthy", ok: true },
      trip_updates: { status: "degraded", ok: false, last_header_ts: marketGhost.asOf },
      station_status: { status: "degraded", ok: false, last_completed_at: marketGhost.asOf },
    },
  };
  const messages = () => buildDegradationAlerts(frame, null).map((a) => a.text).join(" ");
  expect(messages()).toContain("SEPTA trip updates last updated 08:42 ET");
  expect(messages()).not.toContain("positions");
  expect(messages()).toContain("Indego station feed data time unknown");
  frame.feed_health!.vehicles = { status: "degraded", ok: false, last_header_ts: marketGhost.asOf - 60 };
  expect(messages()).toContain("SEPTA positions last updated 08:41 ET. SEPTA trip updates last updated 08:42 ET.");
});

test("Back hides failed replay controls and Forward retries the catalog", async ({ page, baseURL }) => {
  const api = (path: string) => new URL(`/api/${path}`, baseURL).href;
  let attempts = 0;
  await page.route(api("recordings"), (route) => {
    attempts++;
    return route.fulfill({ status: 503 });
  });
  await page.route(api("health"), (route) => route.fulfill({ json: { mode: "live" } }));
  await page.route(api("state"), (route) => route.fulfill({ status: 404 }));
  await page.route(api("service-alerts"), (route) => route.fulfill({ status: 503 }));
  await page.route(api("static"), (route) => route.fulfill({ json: { corridors: [], stations: [], stops: [], bbox: [-75.3, 39.9, -75, 40.1] } }));
  await page.goto("/?mode=live");
  await page.getByRole("button", { name: "Replay", exact: true }).click();
  const failed = page.locator('[data-error-kind="manifest"]');
  await expect(failed).toBeVisible();
  const before = attempts;
  await page.goBack();
  await expect(page.locator(".app")).toHaveAttribute("data-mode", "live");
  await expect(failed).toHaveCount(0);
  await page.goForward();
  await expect(failed).toBeVisible();
  await expect.poll(() => attempts).toBeGreaterThan(before);
});

test("a replay server never publishes its recorded advisories in Live", async ({ page, baseURL }) => {
  const api = (path: string) => new URL(`/api/${path}`, baseURL).href;
  await page.route(api("health"), (route) => route.fulfill({ json: { mode: "replay" } }));
  await page.route(api("state"), (route) => route.fulfill({ status: 404 }));
  await page.route(api("static"), (route) => route.fulfill({ json: { corridors: [], stations: [], stops: [], bbox: [-75.3, 39.9, -75, 40.1] } }));
  await page.route(api("service-alerts"), (route) => route.fulfill({ json: {
    as_of: marketGhost.asOf, alerts: [{ alert_id: "demo", header: "Recorded detour", effect: "DETOUR" }],
  } }));
  await freezeClock(page);
  await page.goto("/?mode=live");
  await expect(page.getByText("Live SEPTA alerts unavailable.")).toBeVisible();
  await expect(page.getByText("Recorded detour")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Server is in replay mode" })).toBeVisible();
});
