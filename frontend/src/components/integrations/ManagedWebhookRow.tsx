// SPDX-License-Identifier: Apache-2.0

/**
 * One row of a managed GitHub webhook, the single markup of every list of them (#2962, UX round 1 B4 on #2988): the
 * CTEM signal sources (GitHubWebhookTargets), Integrations > GitHub > Configuration (WebhooksCard) and an
 * assignment's own webhooks (TriggerCard). Name cut on one line with the full name in the tooltip (hover and focus),
 * scope, one meta line (the last delivery, or the events and age), then icon actions with their tooltip and
 * accessible name: Send a test delivery (when offered), Open on GitHub, Remove after a confirmation. One row height at
 * every width: nothing wraps (UX round 1 B1). Gate: tests_unit/managed-webhook-row-guard.test.ts.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { ManagedWebhook } from "@/types";

/** The webhook's own settings page on GitHub (#2962). */
export function githubHookHref(hook: Pick<ManagedWebhook, "repo" | "org" | "hook_id">): string {
  return hook.org
    ? `https://github.com/organizations/${encodeURIComponent(hook.repo)}/settings/hooks/${hook.hook_id}`
    : `https://github.com/${hook.repo}/settings/hooks/${hook.hook_id}`;
}

export function ManagedWebhookRow({
  hook,
  meta,
  metaTone = "default",
  onPing,
  pinging,
  onRemove,
  removing,
  removeDescription,
}: {
  hook: ManagedWebhook;
  /** The one meta line, already translated: the last delivery, or the events and the age of the webhook. */
  meta: string;
  metaTone?: "default" | "error";
  /** Offered where a test delivery is useful (the CTEM sources). */
  onPing?: () => void;
  pinging?: boolean;
  /** Called once the removal is confirmed. */
  onRemove: () => void;
  removing?: boolean;
  /** What the removal stops, said in the confirmation (already translated). */
  removeDescription: string;
}) {
  const { t_i18n } = useFormatter();
  const [confirming, setConfirming] = useState(false);
  const pingLabel = t_i18n("Send a test delivery");
  const openLabel = t_i18n("Open on GitHub");
  const removeLabel = t_i18n("Remove {name}", { name: hook.repo });
  return (
    <li className="flex h-9 items-center gap-3 content-compact" data-testid="managed-webhook-row" data-hook={hook.hook_id}>
      <span className="flex min-w-0 flex-1 items-center gap-1.5">
        <Icon name={hook.org ? "building-2" : "folder"} size={16} className="shrink-0 text-default-secondary" aria-hidden />
        <Tip content={hook.repo}>
          <span tabIndex={0} className={cn("min-w-0 truncate font-medium", TIP_WRAP_FOCUS_RING)} data-testid="managed-webhook-name">
            {hook.repo}
          </span>
        </Tip>
        <span className="shrink-0 text-default-secondary">{hook.org ? t_i18n("Organization") : t_i18n("Repository")}</span>
      </span>
      <span
        className={cn("min-w-0 truncate", metaTone === "error" ? "text-feedback-error-primary" : "text-default-secondary")}
        data-testid="managed-webhook-meta"
      >
        {meta}
      </span>
      <span className="flex shrink-0 items-center gap-1">
        {onPing && (
          <Tip content={pingLabel}>
            <Button variant="ghost" size="icon" aria-label={pingLabel} disabled={pinging} onClick={onPing} data-testid="managed-webhook-ping">
              <Icon name="send" size={16} aria-hidden />
            </Button>
          </Tip>
        )}
        <Tip content={openLabel}>
          <Button asChild variant="ghost" size="icon">
            <a href={githubHookHref(hook)} target="_blank" rel="noreferrer" aria-label={openLabel} data-testid="managed-webhook-open">
              <Icon name="external-link" size={16} aria-hidden />
            </a>
          </Button>
        </Tip>
        <Tip content={removeLabel}>
          <Button
            variant="ghost"
            size="icon"
            aria-label={removeLabel}
            disabled={removing}
            onClick={() => setConfirming(true)}
            data-testid="managed-webhook-remove"
          >
            <Icon name="trash-2" size={16} aria-hidden />
          </Button>
        </Tip>
      </span>
      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title={t_i18n("Remove the webhook on {target}?", { target: hook.repo })}
        description={removeDescription}
        confirmLabel={t_i18n("Remove the webhook")}
        onConfirm={onRemove}
      />
    </li>
  );
}
