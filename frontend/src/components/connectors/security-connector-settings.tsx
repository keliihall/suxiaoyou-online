"use client";

import { useEffect, useState } from "react";
import { Check, ChevronDown, KeyRound, Loader2 } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { useSetConnectorToken, useUpdateConnectorConfiguration } from "@/hooks/use-connectors";
import type { ConnectorInfo } from "@/types/connectors";

const CONTROL_CLASS =
  "ui-control h-10 min-w-0 w-full rounded-xl border border-[var(--control-border)] bg-[var(--surface-primary)] px-3 text-[13px] text-[var(--text-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--ring)]";

export function SecurityConnectorSettings({
  id,
  connector,
  onSaved,
  onBusyChange,
}: {
  id: string;
  connector: ConnectorInfo;
  onSaved: () => void;
  onBusyChange: (busy: boolean) => void;
}) {
  const { t } = useTranslation("plugins");
  const update = useUpdateConnectorConfiguration();
  const token = useSetConnectorToken();
  const [url, setUrl] = useState(connector.url);
  const [secret, setSecret] = useState("");
  const [targets, setTargets] = useState(
    (connector.allowed_targets ?? []).join("\n"),
  );
  const [connectionTimeout, setConnectionTimeout] = useState(
    connector.connection_timeout ?? 30,
  );
  const [toolTimeout, setToolTimeout] = useState(connector.tool_timeout ?? 300);
  const [concurrency, setConcurrency] = useState(
    connector.max_concurrent_jobs ?? 1,
  );
  const [jobSeconds, setJobSeconds] = useState(
    connector.max_job_seconds ?? 1800,
  );
  const [jobsPerDay, setJobsPerDay] = useState(
    connector.max_jobs_per_day ?? 20,
  );
  const isZap = connector.integration === "zap";
  const busy = update.isPending || token.isPending;
  useEffect(() => {
    onBusyChange(busy);
    return () => onBusyChange(false);
  }, [busy, onBusyChange]);
  const inputId = `security-config-${id}`;
  const advancedInputs = [
    {
      key: "connectionTimeout",
      value: connectionTimeout,
      set: setConnectionTimeout,
      min: 5,
      max: 120,
    },
    {
      key: "toolTimeout",
      value: toolTimeout,
      set: setToolTimeout,
      min: 10,
      max: 300,
    },
    {
      key: "maxConcurrentJobs",
      value: concurrency,
      set: setConcurrency,
      min: 1,
      max: 4,
    },
    {
      key: "maxJobSeconds",
      value: jobSeconds,
      set: setJobSeconds,
      min: 30,
      max: 7200,
    },
    {
      key: "maxJobsPerDay",
      value: jobsPerDay,
      set: setJobsPerDay,
      min: 1,
      max: 100,
    },
  ];

  return (
    <div className="space-y-4 border-t border-[var(--border-subtle)] bg-[var(--surface-secondary)] p-4">
      <form
        className="space-y-4"
        onSubmit={async (event) => {
          event.preventDefault();
          try {
            await update.mutateAsync({
              id,
              ...(isZap ? { url: url.trim() } : {}),
              connection_timeout: connectionTimeout,
              tool_timeout: toolTimeout,
              allowed_targets: targets
                .split(/\r?\n/)
                .map((target) => target.trim())
                .filter(Boolean),
              max_concurrent_jobs: concurrency,
              max_job_seconds: jobSeconds,
              max_jobs_per_day: jobsPerDay,
            });
            onSaved();
          } catch {
            /* Preserve draft fields after rejected configuration. */
          }
        }}
      >
        <label
          className="block space-y-2 text-[13px] font-medium"
          htmlFor={`${inputId}-url`}
        >
          <span>{t("connectorUrl")}</span>
          <input
            id={`${inputId}-url`}
            className={CONTROL_CLASS}
            type="url"
            required
            value={url}
            readOnly={!isZap}
            onChange={(event) => setUrl(event.target.value)}
            disabled={busy}
            autoComplete="off"
            spellCheck={false}
          />
        </label>
        <label
          className="block space-y-2 text-[13px] font-medium"
          htmlFor={`${inputId}-targets`}
        >
          <span>{t("allowedScanTargets")}</span>
          <textarea
            id={`${inputId}-targets`}
            className={`${CONTROL_CLASS} h-24 resize-y py-2`}
            value={targets}
            onChange={(event) => setTargets(event.target.value)}
            disabled={busy}
            placeholder="https://example.com"
            autoComplete="off"
            spellCheck={false}
          />
        </label>
        {/* One complete HTTP(S) URL per line; empty keeps scanning disallowed. */}
        <details className="group">
          <summary className="flex min-h-9 cursor-pointer list-none items-center gap-2 text-[13px] font-medium text-[var(--text-secondary)]">
            <ChevronDown className="h-4 w-4 transition-transform group-open:rotate-180" />
            {t("advancedConnectorSettings")}
          </summary>
          <div className="grid gap-3 pt-3 sm:grid-cols-2">
            {advancedInputs.map((field) => (
              <label
                key={field.key}
                className="space-y-2 text-[13px]"
                htmlFor={`${inputId}-${field.key}`}
              >
                <span>{t(field.key)}</span>
                <input
                  id={`${inputId}-${field.key}`}
                  className={CONTROL_CLASS}
                  type="number"
                  required
                  min={field.min}
                  max={field.max}
                  value={field.value}
                  onChange={(event) => field.set(Number(event.target.value))}
                  disabled={busy}
                />
              </label>
            ))}
          </div>
        </details>
        <div className="flex justify-end">
          <Button
            type="submit"
            size="sm"
            className="h-9 rounded-xl px-4"
            disabled={busy}
          >
            {update.isPending ? (
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
            ) : (
              <Check className="mr-2 h-4 w-4" />
            )}
            {t("saveConfiguration")}
          </Button>
        </div>
      </form>
      {isZap && (
        <form
          className="flex items-end gap-2 border-t border-[var(--border-subtle)] pt-4"
          onSubmit={async (event) => {
            event.preventDefault();
            if (!secret.trim()) return;
            try {
              await token.mutateAsync({ id, token: secret.trim() });
              setSecret("");
            } catch {
              /* Keep input for correction without reflecting server errors. */
            }
          }}
        >
          <label
            className="min-w-0 flex-1 space-y-2 text-[13px] font-medium"
            htmlFor={`${inputId}-secret`}
          >
            <span>{t("zapSecurityKey")}</span>
            <input
              id={`${inputId}-secret`}
              type="password"
              className={CONTROL_CLASS}
              value={secret}
              onChange={(event) => setSecret(event.target.value)}
              placeholder={
                connector.credential_configured
                  ? t("credentialStoredPlaceholder")
                  : undefined
              }
              autoComplete="new-password"
              spellCheck={false}
              disabled={busy}
            />
          </label>
          <Button
            type="submit"
            variant="outline"
            size="icon"
            className="h-10 w-10 shrink-0 rounded-xl"
            aria-label={t("saveSecurityKey")}
            title={t("saveSecurityKey")}
            disabled={busy || !secret.trim()}
          >
            {token.isPending ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <KeyRound className="h-4 w-4" />
            )}
          </Button>
        </form>
      )}
    </div>
  );
}
