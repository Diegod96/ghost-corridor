import { defineConfig, devices } from "@playwright/test";

const staticPort = 41773;
const livePort = 41774;
const host = "127.0.0.1";
const staticUrl = `http://${host}:${staticPort}`;
const liveUrl = `http://${host}:${livePort}`;
const staticDir = ".cache/e2e/static";
const liveDir = ".cache/e2e/live";
// Share the Vite project, with separate build directories and strictly reserved test ports.
const preview = `pnpm exec vite preview --bypass-lock --host ${host} --strictPort`;

export default defineConfig({
  testDir: "./e2e",
  forbidOnly: Boolean(process.env.CI),
  workers: 2,
  reporter: "list",
  use: {
    ...devices["Desktop Chrome"],
    reducedMotion: "reduce",
    serviceWorkers: "block",
    // Exercise the supported no-WebGL UI consistently across CI and developer machines.
    launchOptions: { args: ["--disable-webgl"] },
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  projects: [
    { name: "static-replay", testMatch: ["replay.spec.ts", "map.spec.ts"], use: { baseURL: staticUrl } },
    { name: "live-ui", testMatch: "live.spec.ts", use: { baseURL: liveUrl } },
  ],
  webServer: [
    {
      command: [
        `pnpm build --outDir ${staticDir}`,
        `uv run --directory ../backend --offline --locked python -m app.replay_export --fixtures-dir ../fixtures --out ../web/${staticDir}/demo`,
        `${preview} --outDir ${staticDir} --port ${staticPort}`,
      ].join(" && "),
      env: { VITE_STATIC_DEMO: "true", DEFAULT_RECORDING_ID: "" },
      url: `${staticUrl}/demo/index.json`,
      timeout: 120_000,
    },
    {
      command: [
        `pnpm build --outDir ${liveDir}`,
        `${preview} --outDir ${liveDir} --port ${livePort}`,
      ].join(" && "),
      env: { VITE_STATIC_DEMO: "false" },
      url: liveUrl,
      timeout: 120_000,
    },
  ],
});
