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
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import type { CtemSignalPathSource, CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { useCompleteGitHubWebhookEvents } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { exactCount, formatCount, isCompacted } from "@/lib/number-format";
import { cn } from "@/lib/utils";

/** Why open alerts were not read, and what follows. An unknown reason reads as a failed read. @i18n-keys */
const GAP_LABEL = {
  permission: "Open alerts were not read on {count, plural, one {{shown} repository} other {{shown} repositories}} ({names}): the integration needs the permission {permission}.",
  not_visible: "Open alerts were not read on {count, plural, one {{shown} repository} other {{shown} repositories}} ({names}): the feature is off there, or the integration cannot see it.",
  rate_limited: "Open alerts were not read on {count, plural, one {{shown} repository} other {{shown} repositories}} ({names}): the provider's rate limit was reached. The next daily read tries again.",
  cut: "Open alerts were not all read on {count, plural, one {{shown} repository} other {{shown} repositories}} ({names}): the list is too long.",
  failed: "Open alerts were not read on {count, plural, one {{shown} repository} other {{shown} repositories}} ({names}): the read failed. The next daily read tries again.",
} as const;

type ReadGap = NonNullable<CtemSourceIntegration["read_gaps"]>[number];

/** One reason, its count compact from 1,000 with the exact one on hover and keyboard focus. */
function ReadGapText({ gap }: { gap: ReadGap }) {
  const { t_i18n, intl } = useFormatter();
  const text = t_i18n(GAP_LABEL[gap.reason as keyof typeof GAP_LABEL] ?? GAP_LABEL.failed, {
    count: gap.count,
    shown: formatCount(intl.locale, gap.count),
    names: gap.names.join(", ") + (gap.count > gap.names.length ? ", ..." : ""),
    permission: gap.permission ?? "",
  });
  if (!isCompacted(gap.count)) return <span className="min-w-0 break-words">{text}</span>;
  return (
    <Tip content={t_i18n("{count, plural, one {{shown} repository} other {{shown} repositories}}", { count: gap.count, shown: exactCount(intl.locale, gap.count) })}>
      <span tabIndex={0} className={cn("min-w-0 break-words", TIP_WRAP_FOCUS_RING)} data-testid="ctem-path-source-read-gap-count">
        {text}
      </span>
    </Tip>
  );
}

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
  // Only an administrator can act on it, so a reader is not told to.
  const byHand = isAdmin && events.length > 0 && !integration.managed_webhooks && !!integration.last_delivery_at;
  const gaps = integration.read_gaps ?? [];
  if (!incomplete.length && !byHand && !gaps.length && !message) return null;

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
      {gaps.map((gap) => (
        <span key={gap.reason} className="flex min-w-0 items-start gap-1.5" data-testid="ctem-path-source-read-gap">
          <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0 text-feedback-warning-primary" aria-hidden />
          <ReadGapText gap={gap} />
        </span>
      ))}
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
