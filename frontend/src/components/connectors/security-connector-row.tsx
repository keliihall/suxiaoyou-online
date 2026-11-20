"use client";

import { useEffect, useRef, useState } from "react";
import {
  ExternalLink,
  History,
  Loader2,
  PlugZap,
  Settings2,
  Unplug,
} from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import {
  useConnectorConnect,
  useConnectorDisconnect,
  useConnectorToggle,
  useTestConnector,
} from "@/hooks/use-connectors";
import { IS_DESKTOP, queryKeys } from "@/lib/constants";
import { desktopAPI } from "@/lib/tauri-api";
import type { ConnectorInfo } from "@/types/connectors";
import { SecurityConnectorJobs } from "./security-connector-jobs";
import { SecurityConnectorSettings } from "./security-connector-settings";

const ICON_CLASS = "h-9 w-9 shrink-0 rounded-xl text-[var(--text-secondary)]";

const STATUS_COLORS: Record<string, string> = {
  connected: "bg-[var(--color-success)]",
  needs_auth: "bg-[var(--color-warning)]",
  failed: "bg-[var(--color-destructive)]",
};

/** Creating/enabling a profile never grants a scan target or starts a scan. */
export function SecurityConnectorRow({
  id,
  connector,
}: {
  id: string;
  connector: ConnectorInfo;
}) {
  const { t } = useTranslation("plugins");
  const qc = useQueryClient();
  const toggle = useConnectorToggle();
  const connect = useConnectorConnect();
  const disconnect = useConnectorDisconnect();
  const test = useTestConnector();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [jobsOpen, setJobsOpen] = useState(false);
  const [settingsBusy, setSettingsBusy] = useState(false);
  const [awaitingAuth, setAwaitingAuth] = useState(false);
  const authCleanup = useRef<(() => void) | null>(null);
  const name = connector.name;
  const rawAuthorization = connector.integration === "zap";
  const pending =
    toggle.isPending ||
    connect.isPending ||
    disconnect.isPending ||
    test.isPending ||
    awaitingAuth ||
    settingsBusy;
  const statusLabel = t(
    `connectorStatus_${connector.status}`,
    connector.status,
  );

  useEffect(
    () => () => {
      authCleanup.current?.();
    },
    [],
  );
  useEffect(() => {
    if (connector.status === "connected") authCleanup.current?.();
  }, [connector.status]);

  const handleConnect = async () => {
    authCleanup.current?.();
    // Open synchronously from the user gesture so browsers allow the OAuth popup.
    const popup = IS_DESKTOP
      ? null
      : window.open(
          "",
          "security-connector-auth",
          "width=600,height=700,menubar=no,toolbar=no",
        );
    let requestCompleted = false;
    try {
      const result = await connect.mutateAsync(id);
      requestCompleted = true;
      if (!result.auth_url) {
        popup?.close();
        await qc.invalidateQueries({ queryKey: queryKeys.connectors });
        return;
      }
      const authUrl = new URL(result.auth_url);
      if (!["https:", "http:"].includes(authUrl.protocol))
        throw new Error("Invalid authorization URL");
      if (!IS_DESKTOP && !popup) {
        toast.error(t("connectorPopupBlocked"));
        return;
      }
      setAwaitingAuth(true);
      const timers: number[] = [];
      let stopped = false;
      const cleanup = () => {
        stopped = true;
        timers.forEach((timer) => window.clearTimeout(timer));
        window.removeEventListener("message", handler);
        authCleanup.current = null;
        setAwaitingAuth(false);
      };
      const finish = () => {
        cleanup();
        void qc.invalidateQueries({ queryKey: queryKeys.connectors });
      };
      const handler = (event: MessageEvent) => {
        if (event.origin !== window.location.origin || event.source !== popup)
          return;
        if (
          event.data?.type !== "mcp-auth-complete" &&
          event.data?.type !== "connector-auth-complete"
        )
          return;
        if (result.state && event.data?.state !== result.state) return;
        finish();
      };
      authCleanup.current = cleanup;
      if (IS_DESKTOP) {
        await desktopAPI.openExternal(authUrl.href);
        if (stopped) return;
        timers.push(
          window.setInterval(() => {
            void qc.invalidateQueries({ queryKey: queryKeys.connectors });
          }, 3000),
        );
      } else {
        window.addEventListener("message", handler);
        popup!.location.replace(authUrl.href);
        timers.push(
          window.setInterval(() => {
            if (popup!.closed) finish();
          }, 1000),
        );
      }
      timers.push(window.setTimeout(finish, 300_000));
    } catch {
      popup?.close();
      authCleanup.current?.();
      // The mutation localizes request failures; validation/open failures are local.
      if (requestCompleted) toast.error(t("connectorConnectFailed"));
    }
  };

  return (
    <div
      data-testid={`security-connector-${connector.integration}`}
      className="min-w-0"
    >
      <div className="flex min-w-0 flex-wrap items-center gap-3 px-4 py-3 sm:flex-nowrap">
        <span
          className={`h-2 w-2 shrink-0 rounded-full ${STATUS_COLORS[connector.status] || "bg-[var(--text-tertiary)]"}`}
          title={statusLabel}
          aria-label={statusLabel}
          role="img"
        />
        <div className="min-w-0 flex-1">
          <span className="text-[14px] font-medium text-[var(--text-primary)]">
            {name}
          </span>
          {connector.status === "connected" && (
            <span className="ml-2 text-[12px] text-[var(--text-secondary)]">
              {t("securityToolsCount", { count: connector.tools_count })}
            </span>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <Button
            variant="ghost"
            size="icon"
            className={ICON_CLASS}
            title={t("testConnection")}
            aria-label={t("testConnection")}
            disabled={pending || !connector.enabled}
            onClick={async () => {
              try {
                const result = await test.mutateAsync(id);
                toast.success(
                  t("connectorTestPassed", { count: result.tools_count ?? 0 }),
                );
              } catch {
                /* Shared mutation displays a localized failure. */
              }
            }}
          >
            {test.isPending ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <PlugZap className="h-4 w-4" />
            )}
          </Button>
          {!rawAuthorization && connector.status !== "connected" && (
            <Button
              variant="ghost"
              size="icon"
              className={ICON_CLASS}
              title={t("authorizeConnector")}
              aria-label={t("authorizeConnector")}
              disabled={pending || !connector.enabled}
              onClick={handleConnect}
            >
              {connect.isPending || awaitingAuth ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <ExternalLink className="h-4 w-4" />
              )}
            </Button>
          )}
          {(connector.status === "connected" ||
            connector.credential_configured) && (
            <Button
              variant="ghost"
              size="icon"
              className={ICON_CLASS}
              title={t("disconnect")}
              aria-label={t("disconnect")}
              disabled={pending}
              onClick={() => disconnect.mutate(id)}
            >
              <Unplug className="h-4 w-4" />
            </Button>
          )}
          <Button
            variant="ghost"
            size="icon"
            className={ICON_CLASS}
            title={t("configureConnector")}
            aria-label={t("configureConnector")}
            aria-expanded={settingsOpen}
            disabled={pending}
            onClick={() => setSettingsOpen(!settingsOpen)}
          >
            <Settings2 className="h-4 w-4" />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            className={ICON_CLASS}
            title={t("securityRecentJobs")}
            aria-label={t("securityRecentJobs")}
            aria-expanded={jobsOpen}
            onClick={() => setJobsOpen(!jobsOpen)}
          >
            <History className="h-4 w-4" />
          </Button>
          <Switch
            checked={connector.enabled}
            aria-label={t("enableSecurityConnector", { name })}
            disabled={pending}
            onCheckedChange={(enable) => toggle.mutate({ id, enable })}
          />
        </div>
      </div>
      {settingsOpen && (
        <SecurityConnectorSettings
          id={id}
          connector={connector}
          onSaved={() => setSettingsOpen(false)}
          onBusyChange={setSettingsBusy}
        />
      )}
      {jobsOpen && <SecurityConnectorJobs connectorId={id} />}
    </div>
  );
}

