// SPDX-License-Identifier: Apache-2.0

/**
 * What an integration does not send, or could not read, for this one source (#6860). A delivery of another event never
 * proves the source works, so each gap is said under its integration row:
 * - a webhook XTM One made that leaves out an event of the source: which one, and "Update the webhook" for an
 *   administrator (its URL, its secret and its other events stay as they are);
 * - a webhook made by hand: its events cannot be read from here, so the event to check is named, with where to tick it;
 * - the alerts already open at the provider that the daily read could not list, with the reason.
 */
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import type { CtemSignalPathSource, CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { useCompleteGitHubWebhookEvents } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";

export function SourceWebhookEvents({
  source,
  integration,
  isAdmin,
}: {
  source: CtemSignalPathSource;
  integration: CtemSourceIntegration;
  isAdmin: boolean;
}) {
  const { t_i18n } = useFormatter();
  const qc = useQueryClient();
  const update = useCompleteGitHubWebhookEvents();
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const incomplete = integration.incomplete_webhooks ?? [];
  const events = source.webhook_events ?? [];
  const byHand = events.length > 0 && !integration.managed_webhooks && !!integration.last_delivery_at;
  const gap = integration.read_gap ?? "";
  if (!incomplete.length && !byHand && !gap && !message) return null;

  const complete = (hook: (typeof incomplete)[number]) =>
    update.mutate(
      { integrationId: integration.id, hookId: hook.hook_id },
      {
        onSuccess: () => {
          setMessage({ tone: "ok", text: t_i18n("Webhook updated on {target}.", { target: hook.target }) });
          void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
        },
        onError: (e) => setMessage({ tone: "error", text: e.message }),
      },
    );

  return (
    <div className="flex min-w-0 flex-col gap-1.5" data-testid="ctem-path-source-webhook-events" data-integration={integration.id}>
      {incomplete.map((hook) => (
        <div key={hook.hook_id} className="flex min-w-0 items-center gap-3" data-testid="ctem-path-source-webhook-incomplete">
          <span className="flex min-w-0 flex-1 items-start gap-1.5">
            <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0 text-feedback-warning-primary" aria-hidden />
            <span className="min-w-0 break-words">
              {t_i18n("The webhook on {target} does not send {events}, so this source receives nothing from it.", {
                target: hook.target,
                events: hook.missing.join(", "),
              })}
              {!isAdmin && <> {t_i18n("An administrator can update it.")}</>}
            </span>
          </span>
          {isAdmin && (
            <Button
              variant="secondary"
              size="sm"
              className="shrink-0"
              disabled={update.isPending}
              aria-label={t_i18n("Update the webhook on {target}", { target: hook.target })}
              onClick={() => complete(hook)}
              data-testid="ctem-path-source-webhook-update"
            >
              {t_i18n("Update the webhook")}
            </Button>
          )}
        </div>
      ))}
      {byHand && (
        <span className="flex min-w-0 items-start gap-1.5 text-default-secondary" role="note" data-testid="ctem-path-source-webhook-by-hand-events">
          <Icon name="info" size={16} className="mt-0.5 shrink-0" aria-hidden />
          <span className="min-w-0 break-words">
            {t_i18n("Its webhook was made by hand, so XTM One cannot read which events it sends. In its settings on the provider, check that {events} is ticked.", {
              events: events.join(", "),
            })}
          </span>
        </span>
      )}
      {gap && (
        <span className="flex min-w-0 items-start gap-1.5" data-testid="ctem-path-source-read-gap">
          <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0 text-feedback-warning-primary" aria-hidden />
          <span className="min-w-0 break-words">{t_i18n("Alerts already open were not all read. {reason}", { reason: gap })}</span>
        </span>
      )}
      {message && (
        <span
          className={message.tone === "error" ? "text-feedback-error-primary" : "text-default-secondary"}
          role={message.tone === "error" ? "alert" : "status"}
          data-testid="ctem-path-source-webhook-events-message"
        >
          {message.text}
        </span>
      )}
    </div>
  );
}
