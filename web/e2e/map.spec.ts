import { expect } from "@playwright/test";
import type { CorridorFrame } from "../src/api/client";
import { marketGhost, readDemo, recording, replayAt, test } from "./fixtures";

// All other scenarios exercise the fallback. Use Chromium's software renderer for the pin interactions.
test.use({ launchOptions: { args: ["--use-angle=swiftshader"] } });

test("grouped map reports cycle, stay in sync with keyboard selection and clear incompatible filters", async ({ page }) => {
  await page.goto("/");
  const map = page.getByRole("region", { name: "Corridor map", exact: true });
  const feed = page.getByRole("region", { name: "Incident feed" });
  const shared = map.getByRole("button", { name: /Low bikes.*2 reports/ });
  await expect(shared).toBeInViewport();
  await shared.click();
  const selected = feed.getByRole("button", { pressed: true });
  await expect(selected).toContainText("Broad Street");
  await shared.press("Enter");
  await expect(selected).toContainText("Girard Avenue");
  await expect(shared).toBeFocused();
  await expect(page).toHaveURL(/selected=EV-STARV-girard/);
  const kind = feed.getByRole("combobox", { name: "Filter by incident type" });
  await kind.selectOption("dock_starvation");
  await map.getByRole("button", { name: /Canceled trip/ }).click();
  await expect(kind).toHaveValue("");
  await expect(selected).toContainText("Route 12");
  await selected.press("Space");
  await expect(map.getByRole("button", { pressed: true })).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await map.getByRole("button", { name: "Fit corridors" }).click();
  await expect(shared).toBeInViewport();
});

test("the compact map keeps the selected bike pin when its group anchor is offscreen", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 });
  await page.goto(replayAt(1796650200));
  const bike = page.locator('.incident-card[data-evidence-id^="EV-STARV-broad"]');
  await bike.click();
  await expect(bike).toHaveAttribute("aria-pressed", "true");
  const pin = page.locator('.map-pin[aria-pressed="true"]');
  await expect(pin).toHaveAttribute("data-evidence-id", await bike.getAttribute("data-evidence-id") ?? "");
  await expect(pin).toBeInViewport();
  await checkLabels(page);
  await pin.focus();
  for (const member of [/^EV-STARV-girard/, /^EV-CANCEL-spruce-pine/, /^EV-STARV-broad/]) {
    await page.keyboard.press("Enter");
    await expect(pin).toHaveAttribute("data-evidence-id", member);
    await expect(pin).toBeInViewport();
    await expect(pin).toHaveAttribute("tabindex", "0");
    await expect(pin).toBeFocused();
  }
});

test("cycling nearby reports moves the pin without losing keyboard focus", async ({ page }) => {
  const { asOf } = marketGhost;
  const frame = await readDemo<CorridorFrame>(`${recording}/frames/${asOf}.json`);
  frame.evidence = ["first", "second"].map((id, i) => ({
    ...frame.evidence![0], evidence_id: id, summary: id, lat: 39.952, lon: -75.164 + i * 0.0001,
  }));
  await page.route(`**/frames/${asOf}.json`, (route) => route.fulfill({ json: frame }));
  await page.goto(replayAt(asOf));
  const pin = page.getByRole("button", { name: /2 reports here/ });
  await pin.focus();
  for (const [key, id] of [["Enter", "first"], ["Space", "second"], ["Enter", "first"]]) {
    await page.keyboard.press(key);
    await expect(page.locator('.incident-card[aria-pressed="true"]')).toHaveAttribute("data-evidence-id", id);
    await expect(pin).toBeFocused();
    await expect(pin).toHaveAttribute("data-evidence-id", id);
  }
});

for (const [width, height] of [[320, 568], [375, 667]]) {
  test(`recording controls and both ends of the incident feed remain reachable at ${width}×${height}`, async ({ page }) => {
    const { asOf } = marketGhost;
    const frame = await readDemo<CorridorFrame>(`${recording}/frames/${asOf}.json`);
    frame.service_alerts = ["First advisory", "Last advisory"].map((header) => ({
      alert_id: header, header, effect: "DETOUR", severity: "warning",
      description: "Follow posted signs for replacement stops.", url: "https://example.test/advisory",
    }));
    frame.core_ready = false;
    await page.route(`**/frames/${asOf}.json`, (route) => route.fulfill({ json: frame }));
    await page.setViewportSize({ width, height });
    await page.goto(replayAt(asOf));
    const toggle = page.getByRole("button", { name: /SEPTA service alerts/ });
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    const picker = page.getByRole("button", { name: /Switch recording/ });
    for (const control of [picker, page.getByRole("button", { name: "Replay", exact: true }),
      page.getByRole("button", { name: "Live", exact: true })]) {
      await expect(control).toBeInViewport({ ratio: 1 });
      expect(await control.evaluate((button) => {
        const r = button.getBoundingClientRect();
        return button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      })).toBe(true);
    }
    await picker.click();
    await expect(page.getByRole("heading", { name: "Replay recordings" })).toBeVisible();
    await page.keyboard.press("Escape");
    await toggle.press("Enter");
    await expect(toggle).toBeFocused();
    const cards = page.locator(".incident-card");
    expect(await cards.count()).toBeGreaterThan(1);
    for (const target of [page.getByRole("link", { name: /Last advisory/ }), cards.first(), cards.last(),
      page.getByRole("button", { name: "Open handoff brief" }), page.getByRole("slider")]) {
      await target.focus();
      await expect(target).toBeFocused();
      await expect.poll(() => target.evaluate((node) => {
        const r = node.getBoundingClientRect();
        return node.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      })).toBe(true);
    }
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

test("copying before the first replay frame keeps the requested trip", async ({ page }) => {
  const { asOf, corridor, selected } = marketGhost;
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route(`**/frames/${asOf}.json`, async (route) => {
    await pending;
    await route.continue();
  });
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { value: {
      async writeText(url: string) { document.body.dataset.copied = url; },
    } });
  });
  try {
    await page.goto(replayAt(asOf, corridor, selected));
    await page.locator(".ops-share button").click();
    const link = new URL((await page.locator("body").getAttribute("data-copied"))!);
    expect(link.searchParams.get("selected")).toBe(selected);
    expect(link.searchParams.get("asOf")).toBe(String(asOf));
  } finally {
    release();
  }
  await expect(page.locator(".incident-card[aria-pressed=true]")).toHaveAttribute("data-evidence-id", selected);
});

test("a denied repeat copy clears success and offers the selected link", async ({ page }) => {
  await page.addInitScript(() => {
    let attempts = 0;
    Object.defineProperty(navigator, "clipboard", { value: {
      async writeText() { if (++attempts > 1) throw new Error("Denied"); },
    } });
    document.execCommand = () => false;
  });
  await page.goto(replayAt(marketGhost.asOf));
  await expect(page.locator(".incident-card").first()).toBeVisible();
  const copy = page.locator(".ops-share button");
  await copy.click();
  await expect(copy).toHaveAccessibleName("Copied!");
  await copy.click();
  const link = page.getByRole("textbox", { name: "Shareable link" });
  await expect(link).toBeFocused();
  await expect(copy).toHaveAccessibleName("Copy link");
  expect(await link.evaluate((input: HTMLInputElement) =>
    input.selectionStart === 0 && input.selectionEnd === input.value.length)).toBe(true);
});

test("a missing saved brief offers replay recovery", async ({ page }) => {
  await page.route("**/briefs/**/*.json", (route) => route.fulfill({ status: 404 }));
  await page.goto(replayAt(marketGhost.asOf, marketGhost.corridor));
  await page.getByRole("button", { name: "Open handoff brief" }).click();
  const error = page.locator(".copilot-error");
  await expect(error).toContainText("Choose another time or recording");
  await expect(error).not.toContainText("live ring buffer");
});

test("a delayed clipboard rejection cannot open the previous frame's manual link", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { value: {
      writeText: () => new Promise<void>((_, reject) => {
        window.addEventListener("deny-copy", () => reject(new Error("Denied")), { once: true });
      }),
    } });
    document.execCommand = () => false;
  });
  await page.goto(replayAt(marketGhost.asOf));
  await expect(page.locator(".incident-card").first()).toBeVisible();
  await page.getByRole("button", { name: "Copy link" }).click();
  await page.getByRole("button", { name: "Next tick" }).click();
  await expect(page.locator(".replay-readout strong")).not.toHaveText("08:42 ET");
  await page.evaluate(() => window.dispatchEvent(new Event("deny-copy")));
  await expect(page.getByRole("textbox", { name: "Shareable link" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Copy link" })).toBeVisible();
});

async function checkLabels(page: import("@playwright/test").Page) {
  await expect.poll(() => page.locator(".app-map").evaluate((panel) => {
    const bounds = panel.getBoundingClientRect();
    const obstacles = Array.from(panel.querySelectorAll(
      ".map-controls, .map-key, .ops-corridor-filter, .maplibregl-ctrl-attrib, .map-pin, .map-pin span",
    ), (node) => node.getBoundingClientRect());
    const problems: string[] = [];
    for (const node of panel.querySelectorAll(".map-basemap-badge, .map-pin strong, .map-label")) {
      if (getComputedStyle(node).visibility === "hidden") continue;
      const r = node.getBoundingClientRect();
      if (r.left < bounds.left || r.top < bounds.top || r.right > bounds.right || r.bottom > bounds.bottom ||
          obstacles.some((o) => r.left < o.right && r.right > o.left && r.top < o.bottom && r.bottom > o.top)) {
        problems.push(node.textContent ?? "");
      }
      obstacles.push(r);
    }
    return problems;
  })).toEqual([]);
}

for (const [width, height] of [[320, 568], [375, 667]]) {
  test(`route badges clear the key and each other at ${width}×${height}`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.goto(replayAt(marketGhost.asOf));
    await expect(page.locator(".map-label:visible")).toHaveCount(4);
    await checkLabels(page);
    await page.locator(".map-key summary").click();
    await expect(page.locator(".map-key")).toHaveAttribute("open", "");
    await checkLabels(page);
    await page.locator(".map-key summary").click();
    await expect(page.locator(".map-label:visible")).toHaveCount(4);
    await checkLabels(page);
  });

  test.describe(`offline live map at ${width}×${height}`, () => {
    // The map spec normally targets the static build. Use the other local Playwright server for live mode.
    test.use({ baseURL: "http://127.0.0.1:41774" });
    test("local geometry notice clears selected reports", async ({ page }) => {
      const { asOf } = marketGhost;
      const frame = await readDemo<CorridorFrame>(`${recording}/frames/${asOf}.json`);
      const geometry = await readDemo(`${recording}/static.json`);
      await page.route("https://tiles.openfreemap.org/**", (route) => route.abort());
      await page.route("**/api/static", (route) => route.fulfill({ json: geometry }));
      await page.route("**/api/state", (route) => route.fulfill({
        json: { ...frame, recording_id: "live", frame_id: `live:${asOf}` },
      }));
      await page.route("**/api/health", (route) => route.fulfill({ json: {
        status: "ok", mode: "live", duckdb_version: "fixture", core_ready: true, linkage_ready: true,
        feeds: frame.feed_health, ring_buffer_size: 1, schedule_mismatch: false,
      } }));
      await page.route("**/api/service-alerts", (route) => route.fulfill({ status: 503 }));
      await page.setViewportSize({ width, height });
      await page.goto("/?mode=live");
      await expect(page.locator(".map-basemap-badge")).toBeVisible();
      const cards = page.locator(".incident-card");
      for (const card of [cards.first(), cards.last()]) {
        await card.click();
        await expect(card).toHaveAttribute("aria-pressed", "true");
        await expect(page.locator(".map-pin strong")).toBeVisible();
        await checkLabels(page);
      }
    });
  });
}
