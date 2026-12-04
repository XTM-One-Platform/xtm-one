// SPDX-License-Identifier: Apache-2.0

/**
 * One row of a managed GitHub webhook, the single markup of every list of them (#2962, UX round 1 B4 on #2988): the
 * CTEM signal sources (GitHubWebhookTargets), Integrations > GitHub > Configuration (WebhooksCard) and an
 * assignment's own webhooks (TriggerCard). Name cut on one line with the full name in the tooltip (hover and focus),
 * scope, one meta line (the last delivery, or the events and age), then icon actions with their tooltip and
 * accessible name: Send a test delivery (when offered), Open on GitHub, Remove after a confirmation. One row height at
 * every width: nothing wraps (UX round 1 B1). The name has priority over the meta (UX round 3 B6): the meta is capped
 * at 35% of the row with its full text in a tooltip, the name group keeps a 30% floor and clips its own content, and
 * the scope word stays for screen readers only below the @md container width (the icon already tells an organization
 * from a repository). Gate: tests_unit/managed-webhook-row-guard.test.ts.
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
    <li className="@container flex h-9 items-center gap-3 content-compact" data-testid="managed-webhook-row" data-hook={hook.hook_id}>
      {/* The group clips (the name keeps its floor, UX round 3 B6); its 4 px padding, cancelled by -m-1, leaves room for the name's focus ring (ring-2 + offset-2, UX round 4 B7). */}
      <span className="-m-1 flex min-w-[30%] flex-1 items-center gap-1.5 overflow-hidden p-1" data-testid="managed-webhook-name-group">
        <Icon name={hook.org ? "building-2" : "folder"} size={16} className="shrink-0 text-default-secondary" aria-hidden />
        <Tip content={hook.repo}>
          <span tabIndex={0} className={cn("min-w-0 truncate font-medium", TIP_WRAP_FOCUS_RING)} data-testid="managed-webhook-name">
            {hook.repo}
          </span>
        </Tip>
        <span className="sr-only shrink-0 text-default-secondary @md:not-sr-only">
          {hook.org ? t_i18n("Organization") : t_i18n("Repository")}
        </span>
      </span>
      <Tip content={meta}>
        <span
          className={cn("min-w-0 max-w-[35%] truncate", metaTone === "error" ? "text-feedback-error-primary" : "text-default-secondary")}
          data-testid="managed-webhook-meta"
        >
          {meta}
        </span>
      </Tip>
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
