import { readFile } from "node:fs/promises";
import { expect, test as base, type Page } from "@playwright/test";
import type { RecordingManifest } from "../src/api/client";

export const recording = "rush-hour-phl";
export const marketGhost = {
  asOf: 1796650920,
  corridor: "market-chestnut",
  selected: "EV-GHOST-market-chestnut-963519",
};

export const test = base.extend({
  page: async ({ page, baseURL }, use) => {
    const unexpectedRequests: string[] = [];
    const pageErrors: string[] = [];
    if (!baseURL) throw new Error("Browser tests require a loopback base URL");
    const origin = new URL(baseURL).origin;
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await page.context().route("**/*", async (route) => {
      const { origin: requestOrigin, pathname } = new URL(route.request().url());
      if (requestOrigin !== origin || pathname.startsWith("/api/")) {
        unexpectedRequests.push(`${route.request().method()} ${route.request().url()}`);
        await route.abort();
      } else {
        await route.continue();
      }
    });

    // Live scenarios install explicit page routes for their API responses. Everything else stays local.
    await use(page);
    expect(unexpectedRequests, "nonlocal or unhandled API requests").toEqual([]);
    expect(pageErrors, "uncaught browser errors").toEqual([]);
  },
});

export async function readDemo<T>(path: string): Promise<T> {
  const file = new URL(`../.cache/e2e/static/demo/${path}`, import.meta.url);
  return JSON.parse(await readFile(file, "utf8")) as T;
}

export function replayAt(asOf: number, corridor?: string, selected?: string): string {
  const params = new URLSearchParams({ mode: "replay", recording, asOf: String(asOf) });
  if (corridor) params.set("corridor", corridor);
  if (selected) params.set("selected", selected);
  return `/?${params}`;
}

export async function selectableTicks(recordingId = recording) {
  const manifest = await readDemo<RecordingManifest>(`${recordingId}/manifest.json`);
  return manifest.ticks.filter(
    ({ tick_closed_at: asOf }) => asOf >= manifest.first_selectable_as_of && asOf <= manifest.last_selectable_as_of,
  );
}

export async function expectFrameAt(page: Page, asOf: number) {
  const time = new Date(asOf * 1_000).toLocaleTimeString("en-US", {
    timeZone: "America/New_York",
    hourCycle: "h23",
    hour: "2-digit",
    minute: "2-digit",
  });
  const app = page.locator(".app");
  await expect(app).toHaveAttribute("data-frame-id", new RegExp(`:${asOf}$`));
  if (await app.getAttribute("data-mode") === "replay") {
    await expect(page.locator(".replay-scrubber")).toHaveAttribute("aria-busy", "false");
    await expect(page.locator('[data-error-kind^="frame"]')).toHaveCount(0);
  }
  await expect(page.locator(".replay-readout strong, .live-time")).toContainText(`${time} ET`);
}

export async function freezeClock(page: Page) {
  const tick = marketGhost.asOf * 1_000;
  await page.clock.install({ time: tick - 60_000 });
  await page.clock.pauseAt(tick);
}

export async function expectCopiedLink(page: Page, expected: string) {
  await page.context().grantPermissions(["clipboard-write", "clipboard-read"]);
  await page.getByRole("button", { name: "Copy link" }).click();
  await expect(page.getByRole("button", { name: "Copied!" })).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(expected);
}
