// SPDX-License-Identifier: Apache-2.0

/**
 * The one next step of an integration that feeds a webhook listener but does not deliver yet (#2822, Sam 28 Nov
 * 2026: "Waiting for webhook" alone told nobody what to do). Shown under its integration row, full width:
 * - GitHub, an administrator: "Create the webhook on GitHub" through the integration, on a repository or an
 *   organization, with the CTEM events preselected; the integration's webhook secret is generated first when it has
 *   none (kept in its encrypted config, never shown). Then "Waiting for first delivery" with "Send a test delivery"
 *   and "Check again".
 * - "Set it up by hand", and any other provider: the payload URL to copy, the secret (generated once and shown once
 *   when the integration has none), the content type, the events and a link to the GitHub webhook settings; then
 *   "Check delivery".
 * A reader sees the line saying what is missing, without controls.
 */
import { useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { CopyIconButton } from "@/components/ui/copy-icon-button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import type { CtemSignalPathSource, CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { useAuthConfig } from "@/hooks/api/useAuthApi";
import {
  useCreateGitHubWebhook,
  useGenerateGitHubWebhookSecret,
  useGitHubWebhooks,
  usePingGitHubWebhook,
} from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { platformOrigin } from "@/lib/base-path";
import { CopyableUrl } from "@/pages/integration-detail/CopyableUrl";

/** The 409 code of a webhook secret that would stop the unsigned deliveries an integration already receives (#2854). */
const UNSIGNED_IMPACT_CODE = "webhook_secret_breaks_unsigned";

/** The unsigned receivers a 409 of `ensure_secret` names, or null for any other error (#2854). */
export function unsignedImpact(e: unknown): { webhooks: number; triggers: number } | null {
  const detail = (e as { status?: number; detail?: Record<string, unknown> } | null)?.detail;
  if ((e as { status?: number })?.status !== 409 || !detail || detail.code !== UNSIGNED_IMPACT_CODE) return null;
  return { webhooks: Number(detail.managed_webhooks) || 0, triggers: Number(detail.assignment_triggers) || 0 };
}

/** The GitHub events every CTEM GitHub listener reads: one webhook per integration feeds them all (#2822). */
const GITHUB_CTEM_EVENTS = ["dependabot_alert", "code_scanning_alert"] as const;

/** Whether an integration used on a webhook listener still owes its first verified delivery (#2822). */
export function needsWebhookSetup(i: CtemSourceIntegration): boolean {
  return i.status === "connected" && i.used && (!i.webhook_secret_set || !i.last_delivery_at);
}

function githubSettingsHref(scope: "repo" | "org", target: string): string {
  const name = target.trim();
  if (scope === "org" && name && !name.includes("/")) return `https://github.com/organizations/${encodeURIComponent(name)}/settings/hooks/new`;
  if (scope === "repo" && /^[^/\s]+\/[^/\s]+$/.test(name)) return `https://github.com/${name}/settings/hooks/new`;
  return "https://github.com/settings/organizations";
}

function ManualSteps({
  source,
  integration,
  isAdmin,
  settingsHref,
  onCheck,
}: {
  source: CtemSignalPathSource;
  integration: CtemSourceIntegration;
  isAdmin: boolean;
  settingsHref: string;
  onCheck: () => void;
}) {
  const { t_i18n } = useFormatter();
  const { data: auth } = useAuthConfig();
  const generate = useGenerateGitHubWebhookSecret();
  const [secret, setSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const github = source.provider === "github";
  const url = `${(auth?.base_url || platformOrigin()).replace(/\/$/, "")}/api/hooks/integrations/${integration.id}`;
  return (
    // Each step stays a list item (its number shows); its layout lives on an inner wrapper (#2822, UX round 1 B4).
    <ol className="flex list-decimal flex-col gap-2 pl-5" data-testid="ctem-path-source-webhook-manual">
      <li>
        <div className="flex flex-col gap-1">
          <span>{t_i18n("Payload URL")}</span>
          <CopyableUrl url={url} />
        </div>
      </li>
      <li>
        <div className="flex flex-col gap-1">
          <span>{t_i18n("Secret")}</span>
          {secret ? (
            <span className="flex items-center gap-2" data-testid="ctem-path-source-webhook-secret">
              <code className="flex-1 rounded-sm bg-elevation-hover px-2.5 py-1.5 font-mono-plex break-all select-all">{secret}</code>
              <CopyIconButton value={secret} label={t_i18n("Copy the secret")} className="shrink-0" />
            </span>
          ) : integration.webhook_secret_set ? (
            <span className="text-default-secondary">{t_i18n("Paste the webhook secret set on the integration.")}</span>
          ) : github && isAdmin ? (
            <span className="flex flex-wrap items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                disabled={generate.isPending}
                onClick={() =>
                  generate.mutate(
                    { integrationId: integration.id },
                    { onSuccess: (r) => setSecret(r.webhook_secret), onError: (e) => setError(e.message) },
                  )
                }
                data-testid="ctem-path-source-webhook-generate-secret"
              >
                {t_i18n("Generate the secret")}
              </Button>
              <span className="text-default-secondary">{t_i18n("Shown once: copy it before you leave.")}</span>
            </span>
          ) : (
            <span className="text-default-secondary">{t_i18n("Set a webhook secret on the integration, then paste it on the provider.")}</span>
          )}
        </div>
      </li>
      <li>
        {t_i18n("Content type")}: <code className="text-accent">application/json</code>
      </li>
      {github && (
        <li>
          <div className="flex flex-col gap-1">
            <span>{t_i18n("Events to tick")}</span>
            <span className="font-mono-plex text-default-secondary">{GITHUB_CTEM_EVENTS.join(", ")}</span>
          </div>
        </li>
      )}
      {error && (
        <li className="list-none text-feedback-error-primary" role="alert">
          {error}
        </li>
      )}
      <li className="flex list-none flex-wrap items-center gap-2 pt-1">
        {github ? (
          <Button asChild variant="secondary" size="sm">
            <a href={settingsHref} target="_blank" rel="noreferrer" data-testid="ctem-path-source-webhook-open-github">
              <Icon name="external-link" size={16} aria-hidden />
              {t_i18n("Open the webhook settings on GitHub")}
            </a>
          </Button>
        ) : (
          <Button asChild variant="secondary" size="sm">
            <a href={`/integrations/${integration.id}`} data-testid="ctem-path-source-webhook-open-integration">
              {t_i18n("Open the integration")}
            </a>
          </Button>
        )}
        <Button variant="ghost" size="sm" onClick={onCheck} data-testid="ctem-path-source-webhook-check">
          <Icon name="refresh-cw" size={16} aria-hidden />
          {t_i18n("Check delivery")}
        </Button>
      </li>
    </ol>
  );
}

export function SourceWebhookSetup({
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
  const ids = { scope: useId(), target: useId() };
  const github = source.provider === "github" && integration.id !== "oauth_default";
  const { data: managed } = useGitHubWebhooks(integration.id, github && isAdmin);
  const create = useCreateGitHubWebhook();
  const ping = usePingGitHubWebhook();
  const [scope, setScope] = useState<"repo" | "org">("org");
  const [target, setTarget] = useState("");
  const [manual, setManual] = useState(!github);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [impact, setImpact] = useState<{ webhooks: number; triggers: number } | null>(null);
  // Keyboard focus follows the confirmation: onto "Sign and create" when it shows, back to "Create" on Cancel, never
  // to the page body when the button it was on is disabled or unmounted (#2854, UX round 1 B1).
  const createRef = useRef<HTMLButtonElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const backToCreate = useRef(false);
  useEffect(() => {
    if (impact) {
      confirmRef.current?.focus();
    } else if (backToCreate.current) {
      backToCreate.current = false;
      createRef.current?.focus();
    }
  }, [impact]);
  const cancelSign = () => {
    backToCreate.current = true;
    setImpact(null);
  };
  const hook = (managed?.webhooks ?? []).find((w) => w.target === "integration");
  const check = () => {
    setMessage(null);
    void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
  };
  const createWebhook = (confirmed: boolean) =>
    create.mutate(
      {
        integrationId: integration.id,
        repo: target.trim(),
        org: scope === "org",
        events: [...GITHUB_CTEM_EVENTS],
        ensure_secret: true,
        ...(confirmed ? { confirm_unsigned_impact: true } : {}),
      },
      {
        onSuccess: () => {
          setImpact(null);
          setMessage({ tone: "ok", text: t_i18n("Webhook created. Waiting for its first delivery.") });
          void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
        },
        onError: (e) => {
          const refused = unsignedImpact(e);
          if (refused) {
            setMessage(null);
            setImpact(refused);
            return;
          }
          setImpact(null);
          setMessage({ tone: "error", text: e.message });
          setManual(true);
        },
      },
    );
  const missing = !integration.webhook_secret_set
    ? t_i18n("No signed webhook reaches XTM One from {name} yet.", { name: integration.name })
    : t_i18n("Waiting for the first delivery from {name}.", { name: integration.name });

  return (
    <div
      className="flex flex-col gap-2 rounded-sm bg-elevation-hover p-3"
      data-testid="ctem-path-source-webhook-setup"
      data-integration={integration.id}
    >
      <span className="flex items-center gap-1.5">
        <Icon name="info" size={16} className="shrink-0 text-feedback-info-primary" aria-hidden />
        <span>{missing}</span>
      </span>
      {isAdmin && github && hook && integration.webhook_secret_set && (
        <span className="flex flex-wrap items-center gap-2" data-testid="ctem-path-source-webhook-waiting">
          <span className="text-default-secondary">{t_i18n("Webhook created on {target}.", { target: hook.repo })}</span>
          <Button
            variant="secondary"
            size="sm"
            disabled={ping.isPending}
            onClick={() =>
              ping.mutate(
                { integrationId: integration.id, hookId: hook.hook_id },
                {
                  onSuccess: () => {
                    setMessage({ tone: "ok", text: t_i18n("GitHub sent a test delivery.") });
                    void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
                  },
                  onError: (e) => setMessage({ tone: "error", text: e.message }),
                },
              )
            }
            data-testid="ctem-path-source-webhook-ping"
          >
            {t_i18n("Send a test delivery")}
          </Button>
          <Button variant="ghost" size="sm" onClick={check} data-testid="ctem-path-source-webhook-check-again">
            <Icon name="refresh-cw" size={16} aria-hidden />
            {t_i18n("Check again")}
          </Button>
        </span>
      )}
      {isAdmin && github && !hook && !manual && (
        // Labels above the fields; the fields and the actions share one 36 px row, so every control sits on one centre
        // line (#2822, UX round 1 B2 and B3).
        <span className="flex flex-wrap items-end gap-2" data-testid="ctem-path-source-webhook-create-form">
          <span className="flex w-40 shrink-0 flex-col gap-1">
            <Label id={`${ids.scope}-label`}>{t_i18n("Where")}</Label>
            <Select value={scope} onValueChange={(v) => setScope(v as "repo" | "org")}>
              <SelectTrigger id={ids.scope} aria-labelledby={`${ids.scope}-label`} className="w-full" data-testid="ctem-path-source-webhook-scope">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="org">{t_i18n("Organization")}</SelectItem>
                <SelectItem value="repo">{t_i18n("Repository")}</SelectItem>
              </SelectContent>
            </Select>
          </span>
          <span className="flex w-64 min-w-0 flex-col gap-1">
            <Label id={`${ids.target}-label`}>
              {scope === "org" ? t_i18n("Organization login") : t_i18n("Repository (owner/name)")}
            </Label>
            <Input
              id={ids.target}
              aria-labelledby={`${ids.target}-label`}
              placeholder={scope === "org" ? undefined : t_i18n("owner/name")}
              value={target}
              onChange={(e) => setTarget(e.target.value)}
              data-testid="ctem-path-source-webhook-target"
            />
          </span>
          <span className="flex h-9 items-center gap-2">
            <Button
              ref={createRef}
              disabled={!target.trim() || create.isPending || !!impact}
              onClick={() => createWebhook(false)}
              data-testid="ctem-path-source-webhook-create"
            >
              {t_i18n("Create the webhook on GitHub")}
            </Button>
            <Button variant="link" size="sm" onClick={() => setManual(true)} data-testid="ctem-path-source-webhook-by-hand">
              {t_i18n("Set it up by hand")}
            </Button>
          </span>
        </span>
      )}
      {isAdmin && github && !hook && !manual && impact && (
        // #2854: signing it stops the deliveries it already receives without a secret; said before anything changes.
        <span className="flex flex-col gap-2" role="alert" data-testid="ctem-path-source-webhook-unsigned-impact">
          <span className="flex items-center gap-1.5">
            <Icon name="triangle-alert" size={16} className="shrink-0 text-feedback-warning-primary" aria-hidden />
            <span>
              {t_i18n(
                "{name} already receives unsigned deliveries ({webhooks, plural, one {# webhook} other {# webhooks}}, {triggers, plural, one {# assignment trigger} other {# assignment triggers}}). Once it has a secret, those deliveries stop being accepted until they carry the new secret.",
                { name: integration.name, webhooks: impact.webhooks, triggers: impact.triggers },
              )}
            </span>
          </span>
          <span className="flex flex-wrap items-center gap-2">
            <Button
              ref={confirmRef}
              size="sm"
              disabled={create.isPending}
              onClick={() => createWebhook(true)}
              data-testid="ctem-path-source-webhook-confirm-sign"
            >
              {t_i18n("Sign and create the webhook")}
            </Button>
            <Button variant="ghost" size="sm" onClick={cancelSign} data-testid="ctem-path-source-webhook-cancel-sign">
              {t_i18n("Cancel")}
            </Button>
          </span>
        </span>
      )}
      {message && (
        <span
          className={message.tone === "error" ? "text-feedback-error-primary" : "text-default-secondary"}
          role={message.tone === "error" ? "alert" : "status"}
          data-testid="ctem-path-source-webhook-message"
        >
          {message.text}
        </span>
      )}
      {isAdmin && manual && (
        <ManualSteps source={source} integration={integration} isAdmin={isAdmin} settingsHref={githubSettingsHref(scope, target)} onCheck={check} />
      )}
      {!isAdmin && <span className="text-default-secondary">{t_i18n("An administrator sets its webhook up.")}</span>}
    </div>
  );
}
