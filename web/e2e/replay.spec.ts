import { expect } from "@playwright/test";
import type { RecordingsIndex, RecordingManifest, ShiftBrief } from "../src/api/client";
import { expectCopiedLink, expectFrameAt, freezeClock, marketGhost, readDemo, recording, replayAt, selectableTicks, test } from "./fixtures";

test("static entry loads the default export even when the URL asks for live", async ({ page }) => {
  const { default_recording_id: id } = await readDemo<RecordingsIndex>("index.json");
  const manifest = await readDemo<RecordingManifest>(`${id}/manifest.json`);

  await page.goto("/?mode=live");

  await expect(page).toHaveTitle(/GhostCorridor.*Philadelphia/);
  await expect(page.getByRole("heading", { name: "GhostCorridor" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Live", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Replay", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: /Switch recording, Seeded demo/ })).toBeVisible();
  await expect(page.getByRole("region", { name: "Service alerts" })).toHaveCount(0);
  await expectFrameAt(page, manifest.first_selectable_as_of);
  await expectCopiedLink(page,
    new URL(`/?mode=replay&recording=${id}&asOf=${manifest.first_selectable_as_of}`, page.url()).href,
  );
});

test("the observed evening replay opens on its own first selectable frame", async ({ page }) => {
  const id = "observed-phl-2026-12-11-pm";
  const manifest = await readDemo<RecordingManifest>(`${id}/manifest.json`);
  await page.goto(`/?mode=replay&recording=${id}`);
  await expect(page.getByRole("button", { name: /Switch recording, Observed recording/ })).toBeVisible();
  await expectFrameAt(page, manifest.first_selectable_as_of);
  await expectCopiedLink(page,
    new URL(`/?mode=replay&recording=${id}&asOf=${manifest.first_selectable_as_of}`, page.url()).href,
  );
});

test("incident deep link survives reload and keeps the WebGL fallback and feed in sync", async ({ page }) => {
  const { asOf, corridor, selected } = marketGhost;
  const indexRequests: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/demo/index.json") indexRequests.push(request.url());
  });
  const url = replayAt(asOf, corridor, selected);
  await page.goto(url);

  const filter = page.getByRole("combobox", { name: "Filter by corridor" });
  const fallback = page.getByRole("region", { name: "Corridor map fallback" });
  const feed = page.getByRole("region", { name: "Incident feed" });
  const incident = feed.getByRole("button", { name: /Suspected ghost bus/ });
  const mapIncident = fallback.getByRole("button", { name: selected });

  await expectFrameAt(page, asOf);
  await expect(filter).toHaveValue(corridor);
  await expect(fallback.getByRole("heading", { name: "Corridor coverage" })).toBeVisible();
  await expect(fallback.getByRole("listitem").filter({ hasText: /Market.*Chestnut.*routes 21/ })).toHaveAttribute(
    "aria-current", "true",
  );
  await expect(incident).toHaveAttribute("aria-pressed", "true");
  await expect(mapIncident).toHaveAttribute("aria-pressed", "true");
  await expectCopiedLink(page, page.url());

  await page.reload();
  await expect(incident).toHaveAttribute("aria-pressed", "true");
  await mapIncident.click();
  await expect(incident).toHaveAttribute("aria-pressed", "false");
  await expect(page).toHaveURL(new URL(replayAt(asOf, corridor), page.url()).href);
  await page.goBack();
  await expect(incident).toHaveAttribute("aria-pressed", "true");
  expect(indexRequests, "an explicit recording should load directly").toEqual([]);
});

test("stale recording links require an explicit return to the default", async ({ page }) => {
  const { default_recording_id: id } = await readDemo<RecordingsIndex>("index.json");
  const manifest = await readDemo<RecordingManifest>(`${id}/manifest.json`);
  await page.goto("/?mode=replay&recording=removed-recording");

  const stale = page.getByRole("heading", { name: "Stale Recording Link" });
  await expect(stale).toBeVisible();
  await expect(page).toHaveURL(/recording=removed-recording/);
  await expect(page.getByRole("slider", { name: "Replay position" })).toBeHidden();

  await page.getByRole("button", { name: "Load default recording" }).click();
  await expect(stale).toBeHidden();
  await expect(page.getByRole("button", { name: /Switch recording, Seeded demo/ })).toBeVisible();
  await expectFrameAt(page, manifest.first_selectable_as_of);
});

test("a missing replay tick offers a jump to the first selectable frame", async ({ page }) => {
  const ticks = await selectableTicks();
  const first = ticks[0].tick_closed_at;
  const missing = first + 1;
  await page.goto(replayAt(missing));

  const jumpToFirst = page.getByRole("button", { name: /Go to first frame/ });
  const warning = page.getByRole("alert").filter({ has: jumpToFirst });
  await expect(warning).toContainText(`asOf=${missing}`);
  await jumpToFirst.click();
  await expect(warning).toBeHidden();
  await expect(page).toHaveURL(new URL(replayAt(first), page.url()).href);
  await expectFrameAt(page, first);
});

test("keyboard scrubbing, stepping and playback resolve to the expected frames", async ({ page }) => {
  const ticks = await selectableTicks();
  const penultimate = ticks[ticks.length - 2].tick_closed_at;
  const final = ticks[ticks.length - 1].tick_closed_at;
  await freezeClock(page);
  await page.goto(replayAt(ticks[0].tick_closed_at));
  await expectFrameAt(page, ticks[0].tick_closed_at);

  const slider = page.getByRole("slider", { name: "Replay position" });
  const previous = page.getByRole("button", { name: "Previous tick" });
  const next = page.getByRole("button", { name: "Next tick" });
  const play = page.getByRole("button", { name: "Play replay" });
  const pause = page.getByRole("button", { name: "Pause replay" });
  await expect(previous).toBeDisabled();
  await slider.press("ArrowRight");
  await expect(slider).toHaveValue("1");
  await expect(page).toHaveURL(new URL(replayAt(ticks[1].tick_closed_at), page.url()).href);
  await expectFrameAt(page, ticks[1].tick_closed_at);

  await slider.press("End");
  await expectFrameAt(page, final);
  await expect(next).toBeDisabled();
  await previous.press("Space");
  await expectFrameAt(page, penultimate);

  await play.press("Space");
  await pause.press("Space");
  await page.clock.fastForward(1_500);
  await expectFrameAt(page, penultimate);

  await play.press("Space");
  await expect(pause).toBeVisible();
  await page.clock.fastForward(1_500);
  await expectFrameAt(page, final);
  await expect(play).toBeVisible();
  await expect(next).toBeDisabled();
  await expect(page).toHaveURL(new URL(replayAt(final), page.url()).href);
});

test("a replay brief stays pinned through scrubbing until explicitly refreshed", async ({ page }) => {
  const { asOf, corridor, selected } = marketGhost;
  const ticks = await selectableTicks();
  const next = ticks[ticks.findIndex((tick) => tick.tick_closed_at === asOf) + 1].tick_closed_at;
  const originalBrief = await readDemo<ShiftBrief>(`${recording}/briefs/${asOf}/${corridor}.json`);
  const nextBrief = await readDemo<ShiftBrief>(`${recording}/briefs/${next}/${corridor}.json`);
  await page.goto(replayAt(asOf, corridor));

  const copilot = page.getByRole("complementary", { name: "Copilot" });
  await copilot.getByRole("button", { name: "Open handoff brief" }).click();
  await expect(copilot.getByText("Deterministic template", { exact: true })).toBeVisible();
  await expect(copilot.getByText(originalBrief.frame_id, { exact: true })).toBeVisible();
  await expect(copilot.getByRole("heading", { name: originalBrief.headline, exact: true })).toBeVisible();

  const nextTick = page.getByRole("button", { name: "Next tick" });
  await nextTick.click();
  await expectFrameAt(page, next);
  const pinned = copilot.getByRole("status").filter({ hasText: "This brief is pinned to" });
  await expect(pinned).toBeVisible();
  await expect(copilot.getByText(originalBrief.frame_id, { exact: true })).toBeVisible();

  await copilot.getByRole("group", { name: "Cited evidence" }).getByRole("button", { name: selected }).click();
  await expect(page).toHaveURL(new URL(replayAt(asOf, corridor, selected), page.url()).href);
  await expectFrameAt(page, asOf);
  const cited = page.getByRole("region", { name: "Incident feed" }).getByRole("button", { name: selected });
  await expect(cited).toHaveAttribute("aria-pressed", "true");
  await copilot.getByRole("button", { name: /View pinned brief/ }).click();
  await expect(pinned).toBeHidden();

  await nextTick.click();
  await pinned.getByRole("button", { name: "Refresh for current frame" }).click();
  await expect(copilot.getByText(nextBrief.frame_id, { exact: true })).toBeVisible();
  await expect(copilot.getByText(originalBrief.frame_id, { exact: true })).toBeHidden();
  await expect(pinned).toBeHidden();
  await expectFrameAt(page, next);
});

test("the recording picker resets playback, selection and brief without losing browser history", async ({ page }) => {
  await page.goto(replayAt(marketGhost.asOf, marketGhost.corridor, marketGhost.selected));
  await page.getByRole("button", { name: "Open handoff brief" }).click();
  await expect(page.getByRole("group", { name: "Cited evidence" })).toBeVisible();
  const picker = page.getByRole("button", { name: /Switch recording/ });
  await picker.press("Enter");
  const observed = page.getByRole("button", { name: /^Observed recording/ });
  await expect(observed).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(observed).toBeHidden();
  await picker.click();
  await observed.click();
  const id = "observed-phl-2026-12-11-pm";
  const [first] = await selectableTicks(id);
  await expectFrameAt(page, first.tick_closed_at);
  await expect(page).toHaveURL(new URL(`/?mode=replay&recording=${id}`, page.url()).href);
  await expect(page.getByRole("button", { name: /View pinned brief/ })).toHaveCount(0);
  await expect(page.getByRole("combobox", { name: "Filter by corridor" })).toHaveValue("");
  await expect(page.getByRole("button", { name: "Open handoff brief" })).toBeInViewport();
  const type = page.getByRole("combobox", { name: "Filter by incident type" });
  await type.selectOption("canceled");
  const feed = page.getByRole("region", { name: "Incident feed" });
  await expect(feed.getByRole("button", { name: /Canceled trip/ }).first()).toBeVisible();
  await expect(feed.getByRole("button", { name: /Suspected ghost/ })).toHaveCount(0);
  await expect(page).toHaveURL(/kind=canceled/);
  await page.reload();
  await expect(type).toHaveValue("canceled");
  await expectCopiedLink(page, page.url());
  await page.goBack();
  await expectFrameAt(page, first.tick_closed_at);
  await expect(type).toHaveValue("");
  await page.goForward();
  await expect(type).toHaveValue("canceled");
  await page.goBack();
  await page.goBack();
  await expectFrameAt(page, marketGhost.asOf);
  await expect(type).toHaveValue("");
  await expect(feed.getByRole("button", { name: marketGhost.selected })).toHaveAttribute("aria-pressed", "true");
});

test("mobile keeps replay, incidents and the pinned brief reachable in both themes", async ({ page }) => {
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    const picker = page.getByRole("button", { name: /Switch recording/ });
    await picker.click();
    await page.getByRole("button", { name: /^Observed recording/ }).click();
    await expect(picker).toHaveAccessibleName(/Observed recording/);
    const feed = page.getByRole("region", { name: "Incident feed" });
    const first = feed.getByRole("button").first();
    await expect(first).toBeInViewport();
    await first.press("Space");
    await expect(first).toHaveAttribute("aria-pressed", "true");
    const open = page.getByRole("button", { name: "Open handoff brief" });
    await expect(open).toBeInViewport({ ratio: 1 });
    await open.click();
    await expect(page.getByRole("slider", { name: "Replay position" })).toBeInViewport({ ratio: 1 });
    await page.getByRole("group", { name: "Cited evidence" }).getByRole("button").first().click();
    await expect(feed.getByRole("button", { pressed: true })).toBeInViewport();
    await expect(page.getByRole("button", { name: /View pinned brief/ })).toBeInViewport({ ratio: 1 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  }
});

test("a pinned citation reveals its corridor and restores keyboard focus across filters", async ({ page }) => {
  const { asOf, corridor, selected } = marketGhost;
  await page.goto(replayAt(asOf, "broad"));
  await page.getByRole("combobox", { name: "Brief corridor" }).selectOption(corridor);
  await page.getByRole("button", { name: "Open handoff brief" }).click();
  const citations = page.getByRole("group", { name: "Cited evidence" });
  await expect(citations).toBeVisible();
  await page.getByRole("button", { name: "Jump to end" }).click();
  await expect(page.getByRole("button", { name: "Jump to pinned frame" })).toBeVisible();
  await citations.getByRole("button", { name: selected }).press("Enter");
  await expect(page.getByRole("combobox", { name: "Filter by corridor" })).toHaveValue("");
  await expectFrameAt(page, asOf);
  await expect(page.getByRole("region", { name: "Incident feed" }).getByRole("button", { name: selected })).toBeFocused();
  await expect(page).toHaveURL(new URL(replayAt(asOf, undefined, selected), page.url()).href);
});

test("a catalog failure leaves a shared recording usable and offers a retry", async ({ page }) => {
  const { asOf, corridor, selected } = marketGhost;
  await page.route("**/demo/index.json", (route) => route.fulfill({ status: 503 }), { times: 1 });
  await page.goto(replayAt(asOf, corridor, selected));
  await page.getByRole("button", { name: /Switch recording/ }).click();
  const retry = page.getByRole("button", { name: /Could not load recordings/ });
  await expect(retry).toBeVisible();
  await expectFrameAt(page, asOf);
  await retry.click();
  await page.getByRole("button", { name: /^Seeded demo/ }).click();
  await expect(page).toHaveURL(new URL(replayAt(asOf, corridor, selected), page.url()).href);
});

test("keyboard users can bypass the map and a long feed to reach the brief", async ({ page }) => {
  await page.goto("/?mode=replay&recording=observed-phl-2026-12-11-pm");
  await expect(page.getByRole("button", { name: "Open handoff brief" })).toBeEnabled();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Skip to incidents" })).toBeFocused();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("combobox", { name: "Brief corridor" })).toBeFocused();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("group", { name: "Cited evidence" })).toBeVisible();
});

test("slow playback shares only the displayed evidence and a manual seek wins", async ({ page }) => {
  const { asOf, corridor, selected } = marketGhost;
  const ticks = await selectableTicks();
  const index = ticks.findIndex((t) => t.tick_closed_at === asOf);
  const next = ticks[index + 1].tick_closed_at;
  const later = ticks[index + 2].tick_closed_at;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  await page.route(`**/frames/${next}.json`, async (route) => {
    await gate;
    await route.continue();
  });
  await freezeClock(page);
  await page.goto(replayAt(asOf, corridor, selected));
  await expectFrameAt(page, asOf);
  const original = page.url();
  await page.getByRole("button", { name: "Play replay" }).click();
  await page.clock.fastForward(1500);
  await expect(page.locator(".replay-scrubber")).toHaveAttribute("aria-busy", "true");
  await page.clock.fastForward(3000);
  await expect(page).toHaveURL(new RegExp(`asOf=${next}`));
  await expect(page.locator(".replay-readout strong")).toHaveText("08:42 ET");
  await expectCopiedLink(page, original);
  const slider = page.getByRole("slider");
  await slider.press("ArrowRight");
  await expectFrameAt(page, later);
  release();
  await expect(slider).toBeFocused();
  await page.clock.fastForward(3000);
  await expectFrameAt(page, later);
  await expect(page.getByRole("button", { name: "Play replay" })).toBeVisible();
});

test("first frame and geometry failures recover independently at the same URL", async ({ page }) => {
  const first = (await selectableTicks())[0].tick_closed_at;
  await page.route("**/static.json", (route) => route.fulfill({ status: 404 }), { times: 1 });
  await page.route(`**/frames/${first}.json`, (route) => route.fulfill({ status: 404 }), { times: 1 });
  await page.goto(replayAt(first));
  await expect(page.getByRole("button", { name: /Go to next frame/ })).toBeVisible();
  await expect(page.locator(".replay-scrubber")).toHaveAttribute("aria-busy", "false");
  await expect(page.locator(".replay-readout")).toHaveText(/Unavailable/);
  await expect(page.getByText("Frame unavailable.")).toBeVisible();
  await expect(page.getByText("Stale Recording Link")).toHaveCount(0);
  await page.getByRole("button", { name: "Retry frame" }).click();
  await expectFrameAt(page, first);
  await page.getByRole("button", { name: "Retry map" }).click();
  await expect(page.locator('[data-error-kind="static"]')).toHaveCount(0);
});

test("an invalid timestamp or filter cannot break a pinned recording", async ({ page }) => {
  const first = (await selectableTicks())[0].tick_closed_at;
  for (const bad of [9999999999999, first * 1000]) {
    await page.goto(`${replayAt(bad)}&kind=bogus&corridor=bogus`);
    await expectFrameAt(page, first);
    await expect(page.getByText(/Invalid replay time/)).toBeVisible();
    await expect(page.getByText(/Unknown corridor/)).toBeVisible();
    await expect(page.locator("#incident-filter")).toHaveValue("");
    await expectCopiedLink(page, new URL(replayAt(first), page.url()).href);
  }
});

test("a failed last frame stops playback, clears busy and can be retried", async ({ page }) => {
  const ticks = await selectableTicks();
  const final = ticks.at(-1)!.tick_closed_at;
  await page.route(`**/frames/${final}.json`, (route) => route.fulfill({ status: 500 }), { times: 1 });
  await freezeClock(page);
  await page.goto(replayAt(ticks.at(-2)!.tick_closed_at));
  await expectFrameAt(page, ticks.at(-2)!.tick_closed_at);
  await page.getByRole("button", { name: "Play replay" }).click();
  await page.clock.fastForward(1500);
  await expect(page.locator('[data-error-kind="frame"]')).toBeVisible();
  await expect(page.locator(".replay-scrubber")).toHaveAttribute("aria-busy", "false");
  await expect(page.getByRole("button", { name: "Play replay" })).toBeDisabled();
  await page.getByRole("button", { name: "Retry frame" }).click();
  await expectFrameAt(page, final);
});

test("a malformed singleton can be retried without a dead jump or shortcut", async ({ page }) => {
  const manifest = await readDemo<RecordingManifest>(`${recording}/manifest.json`);
  const tick = (await selectableTicks())[0];
  await page.route("**/manifest.json", (route) => route.fulfill({ json: { ...manifest, ticks: [tick] } }));
  await page.route(`**/frames/${tick.tick_closed_at}.json`, (route) =>
    route.fulfill({ json: { recording_id: recording, frame_id: tick.frame_id, as_of: tick.tick_closed_at + 60 } }),
    { times: 1 });
  await page.goto(replayAt(tick.tick_closed_at));
  const retry = page.getByRole("button", { name: "Retry frame" });
  await expect(retry).toBeVisible();
  await expect(page.getByRole("button", { name: /Go to (first|next) frame/ })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Skip to replay position" })).toHaveCount(0);
  await expect(page.getByRole("slider")).toBeDisabled();
  await retry.click();
  await expectFrameAt(page, tick.tick_closed_at);
});
