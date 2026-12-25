import { expect } from "@playwright/test";
import { test } from "./fixtures";

// All other scenarios exercise the fallback. Use Chromium's software renderer for the pin interactions.
test.use({ launchOptions: { args: ["--use-angle=swiftshader"] } });

test("grouped map reports cycle, stay in sync with keyboard selection and clear incompatible filters", async ({ page }) => {
  await page.goto("/?mode=replay&recording=rush-hour-phl&asOf=1796650320");
  const map = page.getByRole("region", { name: "Corridor map", exact: true });
  const feed = page.getByRole("region", { name: "Incident feed" });
  const shared = map.getByRole("button", { name: /Low bikes.*2 reports/ });
  await expect(shared).toBeInViewport();
  await shared.click();
  const selected = feed.getByRole("button", { pressed: true });
  await expect(selected).toContainText("Broad Street");
  await shared.press("Enter");
  await expect(selected).toContainText("Girard Avenue");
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
