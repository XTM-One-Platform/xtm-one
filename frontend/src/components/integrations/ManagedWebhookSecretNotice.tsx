// SPDX-License-Identifier: Apache-2.0

/**
 * The managed GitHub webhooks that do not sign with the integration's current secret (#7523): each one named, why
 * GitHub was not given it, what to do, and "Send the secret", which nobody has to type again. Drawn above the list of
 * webhooks, in Integrations and in the CTEM source; nothing when every webhook has it.
 */
import { useRef, useState } from "react";
import { Alert } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { useSendGitHubWebhookSecret } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import type { ManagedWebhook } from "@/types";

/** Why GitHub was not given the secret and what to do, per code of the API (`SECRET_ERRORS`). @i18n-keys */
const WEBHOOK_SECRET_ERROR = {
  missing: "GitHub does not find this webhook with the connected account. Check the account's access, or remove the webhook here and create it again.",
  forbidden: "The connected account cannot change this webhook. Connect an account that administers {repo} and may manage its webhooks.",
  credential: "The integration's credential was not accepted. Connect the integration again, then send the secret.",
  rate_limited: "GitHub's rate limit is reached. Wait a few minutes, then send the secret.",
  no_answer: "GitHub did not answer in time. Send the secret again.",
  unreadable: "The webhook secret could not be read where it is stored. Check it on the integration, then send it.",
  refused: "GitHub refused the change.",
} as const;

export function webhooksWithoutSecret(hooks: readonly ManagedWebhook[]): ManagedWebhook[] {
  return hooks.filter((h) => h.secret_state === "failed" || h.secret_state === "pending");
}

export function ManagedWebhookSecretNotice({ integrationId, hooks }: { integrationId: string; hooks: readonly ManagedWebhook[] }) {
  const { t_i18n } = useFormatter();
  const send = useSendGitHubWebhookSecret();
  const [sending, setSending] = useState(false);
  const [said, setSaid] = useState("");
  const statusRef = useRef<HTMLSpanElement>(null);
  const waiting = webhooksWithoutSecret(hooks);

  const why = (hook: ManagedWebhook) => {
    if (hook.secret_state === "pending") return t_i18n("GitHub was not sent the secret yet.");
    const code = (hook.secret_error ?? "refused") as keyof typeof WEBHOOK_SECRET_ERROR;
    return t_i18n(WEBHOOK_SECRET_ERROR[code] ?? WEBHOOK_SECRET_ERROR.refused, { repo: hook.repo });
  };
  const sendTo = async (targets: readonly ManagedWebhook[]) => {
    setSending(true);
    setSaid("");
    const answers = await Promise.allSettled(targets.map((h) => send.mutateAsync({ integrationId, hookId: h.hook_id })));
    const sent = answers.filter((a) => a.status === "fulfilled" && a.value.secret_state === "sent").length;
    const refused = answers.find((a): a is PromiseRejectedResult => a.status === "rejected");
    setSending(false);
    setSaid(
      refused
        ? (refused.reason as Error).message
        : t_i18n("{sent, plural, =0 {No webhook updated} one {# webhook updated} other {# webhooks updated}} out of {total}.", { sent, total: targets.length }),
    );
    // The button may be gone with its row: focus lands on what happened, never on the page body.
    statusRef.current?.focus();
  };

  return (
    <>
      <span
        ref={statusRef}
        tabIndex={-1}
        role="status"
        className={said ? "block rounded-sm content-compact text-default-secondary" : "sr-only"}
        data-testid="managed-webhook-secret-status"
      >
        {said}
      </span>
      {waiting.length > 0 && (
        <Alert
          severity="error"
          title={t_i18n("{count, plural, one {# webhook does not sign with the current secret: its calls are refused} other {# webhooks do not sign with the current secret: their calls are refused}}", { count: waiting.length })}
          description={
            // The Alert writes its description in a paragraph: a list by role, not a <ul>.
            <span role="list" className="flex flex-col gap-2" data-testid="managed-webhook-secret-notice">
              {waiting.map((hook) => (
                <span role="listitem" key={hook.hook_id} className="flex min-w-0 flex-wrap items-center justify-between gap-2" data-hook={hook.hook_id}>
                  <span className="min-w-0 flex-1 basis-64 break-words">
                    <span className="font-medium">{hook.repo}</span>
                    {": "}
                    {why(hook)}
                    {hook.secret_state === "failed" && hook.secret_detail && <> {t_i18n("GitHub said: {message}", { message: hook.secret_detail })}</>}
                  </span>
                  <Button
                    variant="secondary"
                    size="sm"
                    className="shrink-0"
                    disabled={sending}
                    aria-busy={sending || undefined}
                    aria-label={t_i18n("Send the secret to {repo}", { repo: hook.repo })}
                    onClick={() => void sendTo([hook])}
                    data-testid="managed-webhook-secret-send"
                  >
                    {t_i18n("Send the secret")}
                  </Button>
                </span>
              ))}
              {/* Its own last row: beside the list, it would take the width of every reason. */}
              {waiting.length > 1 && (
                <span role="listitem" className="flex justify-end">
                  <Button variant="secondary" size="sm" disabled={sending} onClick={() => void sendTo(waiting)} data-testid="managed-webhook-secret-send-all">
                    {t_i18n("Send to all")}
                  </Button>
                </span>
              )}
            </span>
          }
        />
      )}
    </>
  );
}
