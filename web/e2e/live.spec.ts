import { expect } from "@playwright/test";
import type { CorridorFrame, HealthResponse, StaticPayload } from "../src/api/client";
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
