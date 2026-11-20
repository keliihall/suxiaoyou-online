"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { CircleAlert, Loader2, MessageSquare, RotateCw, Square } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  useAcknowledgeSecurityConnectorJob,
  useCancelSecurityConnectorJob,
  useSecurityConnectorJobs,
} from "@/hooks/use-connectors";

const STATUS_CLASS: Record<string, string> = {
  succeeded: "text-[var(--status-success-text)]",
  failed: "text-[var(--color-destructive)]",
  unknown: "text-[var(--status-warning-text)]",
};

export function SecurityConnectorJobs({
  connectorId,
}: {
  connectorId: string;
}) {
  const { t, i18n } = useTranslation("plugins");
  const jobs = useSecurityConnectorJobs(connectorId);
  const cancel = useCancelSecurityConnectorJob();
  const acknowledge = useAcknowledgeSecurityConnectorJob();
  const [acknowledgeJobId, setAcknowledgeJobId] = useState<string | null>(null);
  const acknowledgeTrigger = useRef<HTMLButtonElement | null>(null);
  const acknowledgeRow = useRef<HTMLElement | null>(null);

  return (
    <TooltipProvider>
      <div
        className="border-t border-[var(--border-subtle)] bg-[var(--surface-secondary)] px-4 py-3"
        data-testid="security-connector-jobs"
        aria-label={t("securityRecentJobs")}
        role="region"
      >
        {jobs.isLoading ? (
          <Loader2
            className="mx-auto my-3 h-4 w-4 animate-spin text-[var(--text-secondary)]"
            aria-label={t("securityJobsLoading")}
          />
        ) : jobs.isError ? (
          <div className="flex items-center justify-between gap-2 text-[13px] text-[var(--text-secondary)]">
            <span>{t("securityJobsUnavailable")}</span>
            <Button
              size="icon"
              variant="ghost"
              className="h-9 w-9 rounded-xl"
              title={t("retry")}
              aria-label={t("retry")}
              onClick={() => {
                void jobs.refetch();
              }}
            >
              <RotateCw className="h-4 w-4" />
            </Button>
          </div>
        ) : !jobs.data?.length ? (
          <p className="py-2 text-[13px] text-[var(--text-secondary)]">
            {t("securityNoJobs")}
          </p>
        ) : (
          <div className="divide-y divide-[var(--border-subtle)]">
            {jobs.data.map((job) => {
              const active = ["queued", "running"].includes(job.status);
              const canRequestStop =
                active ||
                (connectorId === "security-zap" && job.status === "unknown");
              // Cancelling local waiting is not proof that a remote scanner stopped.
              const displayStatus =
                job.status === "cancelled" && job.remote_stop_confirmed === false
                  ? "unknown"
                  : job.status;
              const date = new Date(job.created_at);
              return (
                <div
                  key={job.id}
                  className="flex min-w-0 items-center gap-3 py-2"
                  data-testid={`security-job-${job.id}`}
                >
                  <div className="min-w-0 flex-1" title={job.tool_name}>
                    <span className="text-[13px] text-[var(--text-primary)]">
                      {t("securityJob")}
                    </span>
                    <time
                      dateTime={job.created_at}
                      className="ml-2 text-[12px] text-[var(--text-secondary)]"
                    >
                      {Number.isNaN(date.getTime())
                        ? "—"
                        : date.toLocaleString(i18n.language, {
                            month: "numeric",
                            day: "numeric",
                            hour: "2-digit",
                            minute: "2-digit",
                          })}
                    </time>
                  </div>
                  <span
                    className={`text-[12px] ${STATUS_CLASS[displayStatus] ?? "text-[var(--text-secondary)]"}`}
                    role="status"
                  >
                    {t(`securityJobStatus_${displayStatus}`)}
                  </span>
                  <div className="flex shrink-0 items-center gap-1">
                    {job.session_id && (
                      <Button
                        asChild
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8 rounded-lg text-[var(--text-secondary)]"
                        title={t("securityOpenConversation")}
                        aria-label={t("securityOpenConversation")}
                      >
                        <Link href={`/c/${encodeURIComponent(job.session_id)}`}>
                          <MessageSquare className="h-3.5 w-3.5" />
                        </Link>
                      </Button>
                    )}
                    {job.status === "unknown" &&
                      job.requires_acknowledgement === true && (
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Button
                            variant="ghost"
                            size="icon"
                            className="h-8 w-8 rounded-lg text-[var(--status-warning-text)]"
                            aria-label={t("securityConfirmRemoteStatus")}
                            disabled={acknowledge.isPending}
                            onClick={(event) => {
                              acknowledgeTrigger.current = event.currentTarget;
                              acknowledgeRow.current =
                                event.currentTarget.closest<HTMLElement>(
                                  '[data-testid^="security-job-"]',
                                );
                              setAcknowledgeJobId(job.id);
                            }}
                          >
                            <CircleAlert className="h-3.5 w-3.5" />
                          </Button>
                        </TooltipTrigger>
                        <TooltipContent>
                          {t("securityConfirmRemoteStatus")}
                        </TooltipContent>
                      </Tooltip>
                    )}
                    {canRequestStop && (
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8 rounded-lg text-[var(--text-secondary)]"
                        title={t("securityCancelJob")}
                        aria-label={t("securityCancelJob")}
                        disabled={cancel.isPending}
                        onClick={() => cancel.mutate(job.id)}
                      >
                        {cancel.isPending && cancel.variables === job.id ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Square className="h-3.5 w-3.5" />
                        )}
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
      <Dialog
        open={acknowledgeJobId !== null}
        onOpenChange={(open) => {
          if (!open && !acknowledge.isPending) setAcknowledgeJobId(null);
        }}
      >
        <DialogContent
          role="alertdialog"
          className="w-[calc(100vw-2rem)] max-w-md"
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            if (acknowledgeTrigger.current?.isConnected) {
              acknowledgeTrigger.current.focus();
            } else {
              acknowledgeRow.current
                ?.querySelector<HTMLAnchorElement>("a")
                ?.focus();
            }
          }}
        >
          <DialogHeader>
            <DialogTitle>{t("securityConfirmRemoteStatus")}</DialogTitle>
            <DialogDescription>{t("securityAcknowledgePrompt")}</DialogDescription>
          </DialogHeader>
          <div className="flex justify-end gap-2">
            <Button
              variant="ghost"
              className="rounded-xl"
              disabled={acknowledge.isPending}
              onClick={() => setAcknowledgeJobId(null)}
            >
              {t("cancel")}
            </Button>
            <Button
              className="rounded-xl"
              disabled={acknowledge.isPending || acknowledgeJobId === null}
              onClick={() => {
                if (acknowledgeJobId === null) return;
                acknowledge.mutate(acknowledgeJobId, {
                  onSuccess: () => setAcknowledgeJobId(null),
                });
              }}
            >
              {acknowledge.isPending && (
                <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />
              )}
              {t("securityAcknowledgeConfirm")}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </TooltipProvider>
  );
}
