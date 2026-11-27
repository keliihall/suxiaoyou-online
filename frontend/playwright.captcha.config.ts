import { defineConfig, devices } from "@playwright/test";
import base from "./playwright.config";

// Run the login interaction in Safari's engine as well as Chromium. Keeping this
// configuration scoped avoids multiplying the unrelated workbench test suite.
export default defineConfig({
  ...base,
  testMatch: "cloud-login-captcha.spec.ts",
  workers: 1,
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    { name: "webkit", use: { ...devices["Desktop Safari"] } },
    { name: "mobile-webkit", use: { ...devices["iPhone 13"] } },
  ],
});
