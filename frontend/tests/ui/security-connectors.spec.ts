import { expect, test, type Page } from "@playwright/test";
import { mock苏小有Api, seed苏小有Storage } from "./fixtures/suxiaoyou-api";
import type {
  ConnectorInfo,
  SecurityConnectorJob,
} from "../../src/types/connectors";

type Mutation = { method: string; path: string; body: Record<string, unknown> };

function profile(integration: "zap" | "pencheff"): ConnectorInfo {
  return {
    id: `security-${integration}`,
    name: integration === "zap" ? "ZAP" : "Pencheff",
    url:
      integration === "zap"
        ? "https://127.0.0.1:8282"
        : "https://mcp.pencheff.com/mcp",
    integration,
    transport: "streamable_http",
    type: "remote",
    category: "security",
    description: "",
    source: "custom",
    enabled: false,
    connected: false,
    status: "disabled",
    error: null,
    tools_count: 0,
    referenced_by: [],
    auth_mode: integration === "zap" ? "raw_authorization" : "oauth_bearer",
    credential_url: "",
    credential_configured: false,
    local_approval: null,
    connection_timeout: 30,
    tool_timeout: 300,
    allowed_targets: [],
    max_concurrent_jobs: 1,
    max_job_seconds: 1800,
    max_jobs_per_day: 20,
  };
}

async function setup(
  page: Page,
  options: {
    initial?: "zap" | "pencheff";
    failToken?: boolean;
    failTest?: boolean;
  } = {},
) {
  await seed苏小有Storage(page, { force: true });
  await mock苏小有Api(page);
  const connectors: Record<string, ConnectorInfo> = {};
  if (options.initial) {
    const connector = profile(options.initial);
    connectors[connector.id] = connector;
  }
  const mutations: Mutation[] = [];
  await page.route("**/api/connectors**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    const body = request.postData() ? request.postDataJSON() : {};
    if (method !== "GET") mutations.push({ method, path, body });
    let response: object = { success: true };
    if (path === "/api/connectors") response = { connectors };
    else if (path.startsWith("/api/connectors/presets/")) {
      const integration = path.endsWith("/zap") ? "zap" : "pencheff";
      const connector = profile(integration);
      connectors[connector.id] = connector;
      response = { success: true, connector };
    } else {
      const [, , , id, action] = path.split("/");
      const connector = connectors[id];
      if (!connector)
        throw new Error(`Unexpected connector request ${method} ${path}`);
      if (method === "PATCH") {
        Object.assign(connector, body);
        response = { success: true, connector };
      } else if (action === "enable" || action === "disable") {
        connector.enabled = action === "enable";
        connector.status = connector.enabled ? "needs_auth" : "disabled";
      } else if (action === "test") {
        response = options.failTest
          ? {
              success: false,
              error_code: "connector_test_failed",
              error: "Sensitive upstream diagnostic",
            }
          : { success: true, tools_count: 7, status: "connected" };
      } else if (action === "token") {
        if (options.failToken)
          response = {
            success: false,
            error_code: "invalid_connector_token",
            error: `Invalid ${body.token}`,
          };
        else
          Object.assign(connector, {
            credential_configured: true,
            enabled: true,
            connected: true,
            status: "connected",
            tools_count: 7,
          });
      } else if (action === "connect") {
        response = {
          success: true,
          auth_url: `${new URL(request.url()).origin}/connector-oauth-fixture`,
          state: "oauth-state",
        };
      } else if (action === "disconnect") {
        Object.assign(connector, {
          credential_configured: false,
          connected: false,
          status: "disconnected",
          tools_count: 0,
        });
      } else throw new Error(`Unexpected connector mutation ${method} ${path}`);
    }
    await route.fulfill({ json: response });
  });
  await page.route("**/connector-oauth-fixture", (route) =>
    route.fulfill({
      contentType: "text/html",
      body: "<html><title>Authorization fixture</title><body>Authorization fixture</body></html>",
    }),
  );
  await page.goto("/plugins");
  return { connectors, mutations };
}

test.describe("Security connector settings", () => {
  test("adds disabled profiles without connecting, scanning or storing credentials", async ({
    page,
  }) => {
    const { mutations } = await setup(page);
    await page.getByRole("button", { name: "ZAP", exact: true }).click();
    const zap = page.getByTestId("security-connector-zap");
    await expect(zap).toBeVisible();
    await expect(zap.getByRole("switch")).not.toBeChecked();
    await expect(
      zap.getByRole("button", { name: "Test connection" }),
    ).toBeDisabled();
    await page.getByRole("button", { name: "Pencheff", exact: true }).click();
    const pencheff = page.getByTestId("security-connector-pencheff");
    await expect(pencheff).toBeVisible();
    await expect(
      pencheff.getByRole("button", { name: "Authorize", exact: true }),
    ).toBeDisabled();
    expect(mutations).toEqual([
      { method: "POST", path: "/api/connectors/presets/zap", body: {} },
      { method: "POST", path: "/api/connectors/presets/pencheff", body: {} },
    ]);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      ),
    ).toBe(true);
  });

  test("edits ZAP policy and saves the raw Security Key separately without exposing it", async ({
    page,
  }) => {
    const { mutations } = await setup(page, { initial: "zap" });
    const zap = page.getByTestId("security-connector-zap");
    await zap.getByRole("button", { name: "Configure", exact: true }).click();
    await expect(zap.getByLabel("Connection timeout (seconds)")).toBeHidden();
    await zap
      .getByLabel("MCP Server URL")
      .fill("https://scanner.example.test:8282");
    await zap
      .getByLabel("Allowed targets", { exact: true })
      .fill("https://target.example.test\nhttp://target.example.test:8080");
    await zap.getByText("Advanced", { exact: true }).click();
    await zap.getByLabel("Connection timeout (seconds)").fill("40");
    await zap.getByRole("button", { name: "Save settings" }).click();
    await expect.poll(() => mutations.length).toBe(1);
    expect(mutations[0]).toEqual({
      method: "PATCH",
      path: "/api/connectors/security-zap",
      body: {
        url: "https://scanner.example.test:8282",
        connection_timeout: 40,
        tool_timeout: 300,
        allowed_targets: [
          "https://target.example.test",
          "http://target.example.test:8080",
        ],
        max_concurrent_jobs: 1,
        max_job_seconds: 1800,
        max_jobs_per_day: 20,
      },
    });
    await zap.getByRole("button", { name: "Configure", exact: true }).click();
    const secret = zap.getByLabel("ZAP Security Key", { exact: true });
    await expect(secret).toHaveAttribute("type", "password");
    await secret.fill("raw-security-key-fixture");
    await zap.getByRole("button", { name: "Save Security Key" }).click();
    await expect(secret).toHaveValue("");
    expect(mutations[1]).toEqual({
      method: "POST",
      path: "/api/connectors/security-zap/token",
      body: { token: "raw-security-key-fixture" },
    });
    await expect(page.locator("body")).not.toContainText(
      "raw-security-key-fixture",
    );
    await expect(zap.getByRole("switch")).toBeChecked();
    await zap.getByRole("button", { name: "Test connection" }).click();
    await expect(
      page.getByText("Connected · 7 tools", { exact: true }),
    ).toBeVisible();
    expect(mutations[2].path).toBe("/api/connectors/security-zap/test");
    expect(
      mutations.every(({ path }) => !/scan|tool.call|job/.test(path)),
    ).toBe(true);
  });

  test("does not start OAuth on enable and accepts only its matching popup callback", async ({
    page,
  }) => {
    const { mutations } = await setup(page, { initial: "pencheff" });
    const connector = page.getByTestId("security-connector-pencheff");
    await connector.getByRole("switch").click();
    await expect(connector.getByRole("switch")).toBeChecked();
    expect(mutations.map(({ path }) => path)).toEqual([
      "/api/connectors/security-pencheff/enable",
    ]);
    await connector
      .getByRole("button", { name: "Configure", exact: true })
      .click();
    await expect(connector.getByLabel("MCP Server URL")).toHaveAttribute(
      "readonly",
      "",
    );
    await expect(connector.getByLabel("MCP Server URL")).toHaveValue(
      "https://mcp.pencheff.com/mcp",
    );
    const popupPromise = page.waitForEvent("popup");
    await connector
      .getByRole("button", { name: "Authorize", exact: true })
      .click();
    const popup = await popupPromise;
    await popup.waitForURL("**/connector-oauth-fixture");
    await popup.evaluate(() =>
      window.opener.postMessage(
        { type: "connector-auth-complete", state: "wrong-state" },
        window.location.origin,
      ),
    );
    await expect(
      connector.getByRole("button", { name: "Authorize", exact: true }),
    ).toBeDisabled();
    await popup.evaluate(() =>
      window.opener.postMessage(
        { type: "connector-auth-complete", state: "oauth-state" },
        window.location.origin,
      ),
    );
    await expect(
      connector.getByRole("button", { name: "Authorize", exact: true }),
    ).toBeEnabled();
    await popup.close();
    expect(mutations.map(({ path }) => path)).toEqual([
      "/api/connectors/security-pencheff/enable",
      "/api/connectors/security-pencheff/connect",
    ]);
  });

  test("shows localized failures while preserving secrets in password inputs only", async ({
    page,
  }) => {
    await setup(page, { initial: "zap", failToken: true, failTest: true });
    const zap = page.getByTestId("security-connector-zap");
    await zap.getByRole("switch").click();
    await zap.getByRole("button", { name: "Test connection" }).click();
    await expect(
      page.getByText("Connection test failed", { exact: true }),
    ).toBeVisible();
    await expect(page.locator("body")).not.toContainText(
      "Sensitive upstream diagnostic",
    );
    await zap.getByRole("button", { name: "Configure", exact: true }).click();
    await zap
      .getByLabel("ZAP Security Key", { exact: true })
      .fill("rejected-secret-fixture");
    await zap.getByRole("button", { name: "Save Security Key" }).click();
    await expect(
      page.getByText("The connector token is invalid", { exact: true }),
    ).toBeVisible();
    await expect(
      zap.getByLabel("ZAP Security Key", { exact: true }),
    ).toHaveValue("rejected-secret-fixture");
    await expect(page.locator("body")).not.toContainText(
      "rejected-secret-fixture",
    );
  });

  test("polls active jobs, requests remote stop once, and preserves unknown stop status", async ({
    page,
  }) => {
    await setup(page, { initial: "zap" });
    await page.clock.install();
    let reads = 0;
    let cancellations = 0;
    const job: SecurityConnectorJob = {
      id: "job-active",
      connector_id: "security-zap",
      session_id: "session-fixture",
      tool_name: "zap_start_active_scan",
      status: "running",
      created_at: "2026-11-21T09:00:00Z",
      updated_at: "2026-11-21T09:00:00Z",
      artifacts: [
        {
          path: "/tenant/private/report.md",
          name: "report.md",
          mime_type: "text/markdown",
        },
      ],
      remote_stop_confirmed: null,
    };
    await page.route("**/api/connectors/security-jobs**", async (route) => {
      if (route.request().method() === "POST") {
        expect(new URL(route.request().url()).pathname).toBe(
          "/api/connectors/security-jobs/job-active/cancel",
        );
        cancellations += 1;
        job.status = "cancel_requested";
        job.remote_stop_confirmed = false;
        await route.fulfill({ json: { success: true, job } });
      } else {
        reads += 1;
        expect(
          new URL(route.request().url()).searchParams.get("connector_id"),
        ).toBe("security-zap");
        await route.fulfill({ json: { jobs: [job] } });
      }
    });
    const zap = page.getByTestId("security-connector-zap");
    expect(reads).toBe(0);
    await zap.getByRole("button", { name: "Recent jobs", exact: true }).click();
    await expect(
      zap.getByTestId("security-job-job-active").getByRole("status"),
    ).toHaveText("Running");
    await expect(
      zap.getByRole("link", { name: "Open conversation" }),
    ).toHaveAttribute("href", "/c/session-fixture");
    await expect(page.locator("body")).not.toContainText(
      "/tenant/private/report.md",
    );
    await zap.getByRole("button", { name: "Request stop" }).click();
    await expect(zap.getByRole("status")).toHaveText("Stop requested");
    expect(cancellations).toBe(1);
    await expect(zap.getByRole("button", { name: "Request stop" })).toHaveCount(
      0,
    );
    job.status = "unknown";
    await page.clock.fastForward(5_100);
    await expect(zap.getByRole("status")).toHaveText("Status unknown");
    const terminalReads = reads;
    await page.clock.fastForward(15_000);
    expect(reads).toBe(terminalReads);
  });

  test("limits visible history to twenty and never calls an unconfirmed remote stop cancelled", async ({
    page,
  }) => {
    await setup(page, { initial: "pencheff" });
    const jobs: SecurityConnectorJob[] = Array.from(
      { length: 25 },
      (_, index) => ({
        id: `job-${index}`,
        connector_id: "security-pencheff",
        session_id: "session-fixture",
        tool_name: "scan_injection",
        status: index === 0 ? "cancelled" : "succeeded",
        created_at: "2026-11-21T09:00:00Z",
        updated_at: "2026-11-21T09:00:00Z",
        artifacts: [],
        remote_stop_confirmed: index === 0 ? false : null,
      }),
    );
    await page.route("**/api/connectors/security-jobs**", (route) =>
      route.fulfill({ json: { jobs } }),
    );
    const pencheff = page.getByTestId("security-connector-pencheff");
    await pencheff
      .getByRole("button", { name: "Recent jobs", exact: true })
      .click();
    await expect(
      pencheff.locator('[data-testid^="security-job-job-"]'),
    ).toHaveCount(20);
    await expect(
      pencheff.getByTestId("security-job-job-0").getByRole("status"),
    ).toHaveText("Status unknown");
    await expect(pencheff.getByTestId("security-job-job-20")).toHaveCount(0);
    await expect(
      pencheff.getByRole("button", { name: "Request stop" }),
    ).toHaveCount(0);
    await pencheff
      .getByRole("button", { name: "Recent jobs", exact: true })
      .click();
    await expect(
      pencheff.getByRole("region", { name: "Recent jobs" }),
    ).toHaveCount(0);
  });

  test("acknowledges unknown remote status only after confirmation and keeps it unknown", async ({
    page,
  }) => {
    await setup(page, { initial: "zap" });
    const mutations: Mutation[] = [];
    const job: SecurityConnectorJob = {
      id: "job-unknown-ack",
      connector_id: "security-zap",
      session_id: "session-fixture",
      tool_name: "zap_start_active_scan",
      status: "unknown",
      created_at: "2026-11-21T09:00:00Z",
      updated_at: "2026-11-21T09:00:00Z",
      artifacts: [],
      remote_stop_confirmed: false,
      requires_acknowledgement: true,
    };
    await page.route("**/api/connectors/security-jobs**", async (route) => {
      const request = route.request();
      if (request.method() === "POST") {
        const path = new URL(request.url()).pathname;
        const body = request.postDataJSON();
        mutations.push({ method: "POST", path, body });
        expect(path).toBe(
          "/api/connectors/security-jobs/job-unknown-ack/acknowledge",
        );
        expect(body).toEqual({ acknowledge_remote_may_run: true });
        job.requires_acknowledgement = false;
        await route.fulfill({ json: { success: true, job } });
      } else {
        await route.fulfill({ json: { jobs: [job] } });
      }
    });
    const zap = page.getByTestId("security-connector-zap");
    await zap.getByRole("button", { name: "Recent jobs", exact: true }).click();
    const row = zap.getByTestId("security-job-job-unknown-ack");
    const acknowledge = row.getByRole("button", {
      name: "Confirm remote status",
      exact: true,
    });
    await expect(acknowledge).toBeVisible();
    await expect(acknowledge).toHaveText("");
    await expect(page.getByText(/The remote scan may still be running/)).toHaveCount(0);
    await acknowledge.click();
    const dialog = page.getByRole("alertdialog", { name: "Confirm remote status" });
    await expect(dialog).toContainText(
      "The remote scan may still be running. Check its status on the scanning platform first. Continuing will release the limit on new jobs.",
    );
    expect(mutations).toEqual([]);
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(acknowledge).toBeVisible();
    expect(mutations).toEqual([]);
    await acknowledge.click();
    await dialog.getByRole("button", { name: "Release limit", exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(acknowledge).toHaveCount(0);
    await expect(row.getByRole("status")).toHaveText("Status unknown");
    await expect(row.getByRole("button", { name: "Request stop" })).toBeVisible();
    expect(mutations).toHaveLength(1);
    expect(job.status).toBe("unknown");
    expect(job.remote_stop_confirmed).toBe(false);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      ),
    ).toBe(true);
  });

  test("retries unknown ZAP stops and keeps acknowledgement available after failed confirmation", async ({
    page,
  }) => {
    await setup(page, { initial: "zap" });
    let cancellations = 0;
    let acknowledgements = 0;
    const job: SecurityConnectorJob = {
      id: "job-unknown-retry",
      connector_id: "security-zap",
      session_id: "session-fixture",
      tool_name: "zap_start_spider",
      status: "unknown",
      created_at: "2026-11-21T09:00:00Z",
      updated_at: "2026-11-21T09:00:00Z",
      artifacts: [],
      remote_stop_confirmed: false,
      requires_acknowledgement: true,
    };
    await page.route("**/api/connectors/security-jobs**", async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (request.method() === "GET") {
        await route.fulfill({ json: { jobs: [job] } });
      } else if (path.endsWith("/acknowledge")) {
        acknowledgements += 1;
        expect(request.postDataJSON()).toEqual({ acknowledge_remote_may_run: true });
        await route.fulfill({
          json: { success: false, error: "Sensitive scanner diagnostic" },
        });
      } else {
        expect(path).toBe(
          "/api/connectors/security-jobs/job-unknown-retry/cancel",
        );
        cancellations += 1;
        if (cancellations === 2) {
          job.status = "cancelled";
          job.remote_stop_confirmed = true;
          job.requires_acknowledgement = false;
        }
        await route.fulfill({ json: { success: true, job } });
      }
    });
    const zap = page.getByTestId("security-connector-zap");
    await zap.getByRole("button", { name: "Recent jobs", exact: true }).click();
    const row = zap.getByTestId("security-job-job-unknown-retry");
    await row.getByRole("button", { name: "Request stop" }).click();
    await expect.poll(() => cancellations).toBe(1);
    await expect(row.getByRole("status")).toHaveText("Status unknown");
    const acknowledge = row.getByRole("button", {
      name: "Confirm remote status",
      exact: true,
    });
    await acknowledge.click();
    const dialog = page.getByRole("alertdialog", { name: "Confirm remote status" });
    await dialog.getByRole("button", { name: "Release limit", exact: true }).click();
    await expect(page.getByText("Failed to confirm remote status", { exact: true })).toBeVisible();
    await expect(page.locator("body")).not.toContainText("Sensitive scanner diagnostic");
    await expect(dialog).toBeVisible();
    expect(acknowledgements).toBe(1);
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(acknowledge).toBeVisible();
    await row.getByRole("button", { name: "Request stop" }).click();
    await expect(row.getByRole("status")).toHaveText("Cancelled");
    expect(cancellations).toBe(2);
    await expect(acknowledge).toHaveCount(0);
    await expect(row.getByRole("button", { name: "Request stop" })).toHaveCount(0);
  });
});
