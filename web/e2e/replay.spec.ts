import { expect } from "@playwright/test";
import type { RecordingsIndex, RecordingManifest, ShiftBrief } from "../src/api/client";
import { expectFrameAt, freezeClock, marketGhost, readDemo, recording, replayAt, selectableTicks, test } from "./fixtures";

test("static entry loads the default export even when the URL asks for live", async ({ page }) => {
  const { default_recording_id: id } = await readDemo<RecordingsIndex>("index.json");
  const manifest = await readDemo<RecordingManifest>(`${id}/manifest.json`);

  await page.goto("/?mode=live");

  await expect(page).toHaveTitle(/GhostCorridor.*Philadelphia/);
  await expect(page.getByRole("heading", { name: "GhostCorridor · PHL" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Live", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Replay", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText(manifest.label, { exact: true })).toBeVisible();
  await expectFrameAt(page, manifest.first_selectable_as_of);
  await expect(page.getByRole("textbox", { name: "Shareable link" })).toHaveValue(
    new URL(`/?mode=replay&recording=${id}&asOf=${manifest.first_selectable_as_of}`, page.url()).href,
  );
});

test("the observed evening replay opens on its own first selectable frame", async ({ page }) => {
  const id = "observed-phl-2026-12-11-pm";
  const manifest = await readDemo<RecordingManifest>(`${id}/manifest.json`);
  await page.goto(`/?mode=replay&recording=${id}`);
  await expect(page.getByText(manifest.label, { exact: true })).toBeVisible();
  await expectFrameAt(page, manifest.first_selectable_as_of);
  await expect(page.getByRole("textbox", { name: "Shareable link" })).toHaveValue(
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
  const incident = feed.getByRole("button", { name: selected, exact: true });
  const mapIncident = fallback.getByRole("button", { name: selected, exact: true });

  await expect(page.getByText("08:42 ET · Frame #0842", { exact: true })).toBeVisible();
  await expect(filter).toHaveValue(corridor);
  await expect(fallback.getByRole("heading", { name: "Corridor coverage" })).toBeVisible();
  await expect(fallback.getByRole("listitem").filter({ hasText: /Market.*Chestnut.*routes 21/ })).toHaveAttribute(
    "aria-current", "true",
  );
  await expect(incident).toHaveAttribute("aria-pressed", "true");
  await expect(mapIncident).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("textbox", { name: "Shareable link" })).toHaveValue(page.url());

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
  await expect(page.getByText(manifest.label, { exact: true })).toBeVisible();
  await expectFrameAt(page, manifest.first_selectable_as_of);
});

test("a missing replay tick offers a jump to the first selectable frame", async ({ page }) => {
  const ticks = await selectableTicks();
  const first = ticks[0].tick_closed_at;
  const missing = first + 1;
  await page.goto(replayAt(missing));

  const jumpToFirst = page.getByRole("button", { name: /Jump to first selectable tick/ });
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
  const pinned = copilot.getByRole("status").filter({ hasText: "Pinned to earlier/other frame" });
  await expect(pinned).toBeVisible();
  await expect(copilot.getByText(originalBrief.frame_id, { exact: true })).toBeVisible();

  await copilot.getByRole("group", { name: "Cited evidence" }).getByRole("button", { name: selected }).click();
  await expect(page).toHaveURL(new URL(replayAt(asOf, corridor, selected), page.url()).href);
  await expectFrameAt(page, asOf);
  await expect(pinned).toBeHidden();

  await nextTick.click();
  await pinned.getByRole("button", { name: "Refresh for current frame" }).click();
  await expect(copilot.getByText(nextBrief.frame_id, { exact: true })).toBeVisible();
  await expect(copilot.getByText(originalBrief.frame_id, { exact: true })).toBeHidden();
  await expect(pinned).toBeHidden();
  await expectFrameAt(page, next);
});
