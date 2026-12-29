import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 2 : 0,
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: "http://localhost:3301",
    trace: "on-first-retry",
    screenshot: "only-on-failure",
    // A machine with a preinstalled Chromium of another Playwright release (a cloud session)
    // points here; scripts/local_ci.py sets it from PLAYWRIGHT_BROWSERS_PATH.
    launchOptions: { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || undefined },
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: "node e2e/mock-api.mjs",
      url: "http://127.0.0.1:8200/health",
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: "API_INTERNAL_URL=http://127.0.0.1:8200 API_READ_TIMEOUT_MS=250 npm run dev -- --port 3301",
      url: "http://localhost:3301/system",
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
