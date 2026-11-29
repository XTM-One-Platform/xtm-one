// SPDX-License-Identifier: Apache-2.0

/**
 * The GitHub webhooks of one integration feeding the CTEM GitHub listeners, one per organization or repository
 * (#2962, Sam 29 Nov 2026: one integration covers several organizations, and what it covers stays visible and
 * editable after the first delivery). Every webhook shares the integration's payload URL and its one secret, so a
 * webhook added later reuses the secret, never regenerates it.
 * - GitHubWebhookCreateForm: Where (organization or repository), the login or owner/name (the organizations the
 *   integration reaches suggested), "Create the webhook on GitHub"; the unsigned-impact confirmation of #2854.
 * - GitHubWebhookTargets: the list (name, scope, last delivery as GitHub reports it), per webhook Send a test
 *   delivery, Open on GitHub and Remove (confirmed), and "Add an organization or repository" at any time.
 */
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import type { CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import {
  useCreateGitHubWebhook,
  useDeleteGitHubWebhook,
  useGitHubWebhooks,
  useIntegrationElements,
  usePingGitHubWebhook,
} from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import type { ManagedWebhook } from "@/types";

/** The GitHub events every CTEM GitHub listener reads: every webhook of an integration carries them all (#2822). */
export const GITHUB_CTEM_EVENTS = ["dependabot_alert", "code_scanning_alert"] as const;

/** The 409 code of a webhook secret that would stop the unsigned deliveries an integration already receives (#2854). */
const UNSIGNED_IMPACT_CODE = "webhook_secret_breaks_unsigned";

/** The unsigned receivers a 409 of `ensure_secret` names, or null for any other error (#2854). */
export function unsignedImpact(e: unknown): { webhooks: number; triggers: number } | null {
  const detail = (e as { status?: number; detail?: Record<string, unknown> } | null)?.detail;
  if ((e as { status?: number })?.status !== 409 || !detail || detail.code !== UNSIGNED_IMPACT_CODE) return null;
  return { webhooks: Number(detail.managed_webhooks) || 0, triggers: Number(detail.assignment_triggers) || 0 };
}

/** The webhook's own settings page on GitHub (#2962). */
export function githubHookHref(hook: Pick<ManagedWebhook, "repo" | "org" | "hook_id">): string {
  return hook.org
    ? `https://github.com/organizations/${encodeURIComponent(hook.repo)}/settings/hooks/${hook.hook_id}`
    : `https://github.com/${hook.repo}/settings/hooks/${hook.hook_id}`;
}

/** The webhooks of an integration that feed its CTEM listeners (not an assignment's own webhook). */
export function integrationHooks(hooks: ManagedWebhook[] | undefined): ManagedWebhook[] {
  return (hooks ?? []).filter((w) => w.target === "integration");
}

export function GitHubWebhookCreateForm({
  integration,
  scope,
  onScope,
  target,
  onTarget,
  onCreated,
  onManual,
  onCancel,
  trailing,
}: {
  integration: CtemSourceIntegration;
  scope: "repo" | "org";
  onScope: (scope: "repo" | "org") => void;
  target: string;
  onTarget: (target: string) => void;
  onCreated: (text: string) => void;
  /** The creation failed: the steps by hand take over, with the error said. */
  onManual?: (error: string) => void;
  /** Shown as a Cancel beside Create when the form was opened from "Add an organization or repository". */
  onCancel?: () => void;
  /** An action drawn after Create on the same row ("Set it up by hand" in the first setup). */
  trailing?: ReactNode;
}) {
  const { t_i18n } = useFormatter();
  const qc = useQueryClient();
  const ids = { scope: useId(), target: useId(), orgs: useId() };
  const create = useCreateGitHubWebhook();
  const { data: orgs } = useIntegrationElements(scope === "org" ? integration.id : "", "organization");
  const [error, setError] = useState<string | null>(null);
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
  const suggestions = (orgs?.elements ?? []).map((o) => o.id).filter(Boolean);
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
          setError(null);
          onTarget("");
          onCreated(t_i18n("Webhook created on {target}. Waiting for its first delivery.", { target: target.trim() }));
          void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
        },
        onError: (e) => {
          const refused = unsignedImpact(e);
          if (refused) {
            setError(null);
            setImpact(refused);
            return;
          }
          setImpact(null);
          if (onManual) onManual(e.message);
          else setError(e.message);
        },
      },
    );
  return (
    <span className="flex flex-col gap-2">
      {/* Labels above the fields; the fields and the actions share one 36 px row, so every control sits on one centre
          line (#2822, UX round 1 B2 and B3). */}
      <span className="flex flex-wrap items-end gap-2" data-testid="ctem-path-source-webhook-create-form">
        <span className="flex w-40 shrink-0 flex-col gap-1">
          <Label id={`${ids.scope}-label`}>{t_i18n("Where")}</Label>
          <Select value={scope} onValueChange={(v) => onScope(v as "repo" | "org")}>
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
            onChange={(e) => onTarget(e.target.value)}
            list={scope === "org" && suggestions.length ? ids.orgs : undefined}
            autoComplete="off"
            data-testid="ctem-path-source-webhook-target"
          />
          {scope === "org" && suggestions.length > 0 && (
            // The organizations the integration reaches, suggested; any login can still be typed (#2962).
            <datalist id={ids.orgs} data-testid="ctem-path-source-webhook-org-suggestions">
              {suggestions.map((login) => (
                <option key={login} value={login} />
              ))}
            </datalist>
          )}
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
          {onCancel && (
            <Button variant="ghost" onClick={onCancel} data-testid="ctem-path-source-webhook-add-cancel">
              {t_i18n("Cancel")}
            </Button>
          )}
          {trailing}
        </span>
      </span>
      {impact && (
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
      {error && (
        <span className="text-feedback-error-primary" role="alert" data-testid="ctem-path-source-webhook-create-error">
          {error}
        </span>
      )}
    </span>
  );
}

function deliveryLine(
  hook: ManagedWebhook,
  t_i18n: ReturnType<typeof useFormatter>["t_i18n"],
  intl: ReturnType<typeof useFormatter>["intl"],
): { text: string; tone: "default" | "error" } {
  if (hook.github_state === "missing") return { text: t_i18n("Not found on GitHub"), tone: "error" };
  if (hook.github_state === "unreadable") return { text: t_i18n("Last delivery: unknown"), tone: "default" };
  if (!hook.last_delivery_at) return { text: t_i18n("Last delivery: {date}", { date: t_i18n("Never") }), tone: "default" };
  const date = formatShortDateTimeIntl(intl, hook.last_delivery_at);
  const code = hook.last_delivery_code;
  if (code && code >= 400) return { text: t_i18n("Last delivery failed: {date} (HTTP {code})", { date, code: String(code) }), tone: "error" };
  return { text: t_i18n("Last delivery: {date}", { date }), tone: "default" };
}

export function GitHubWebhookTargets({
  integration,
  firstSetupOpen,
}: {
  integration: CtemSourceIntegration;
  /** The first-setup block is shown under the row: while no webhook exists it already offers the form. */
  firstSetupOpen: boolean;
}) {
  const { t_i18n, intl } = useFormatter();
  const qc = useQueryClient();
  const { data } = useGitHubWebhooks(integration.id, true, true);
  const ping = usePingGitHubWebhook();
  const remove = useDeleteGitHubWebhook();
  const [adding, setAdding] = useState(false);
  const [scope, setScope] = useState<"repo" | "org">("org");
  const [target, setTarget] = useState("");
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [removing, setRemoving] = useState<ManagedWebhook | null>(null);
  const addRef = useRef<HTMLButtonElement>(null);
  const hooks = integrationHooks(data?.webhooks);
  const showAdd = hooks.length > 0 || !firstSetupOpen;
  if (!hooks.length && !showAdd) return null;

  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["github-webhooks", integration.id] });
    void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
  };
  const confirmRemove = () => {
    const hook = removing;
    if (!hook) return;
    remove.mutate(
      { integrationId: integration.id, hookId: hook.hook_id },
      {
        onSuccess: () => {
          setMessage({ tone: "ok", text: t_i18n("Webhook removed from {target}.", { target: hook.repo }) });
          refresh();
          // The row is gone: focus lands on the Add button, never on the page body.
          addRef.current?.focus();
        },
        onError: (e) => setMessage({ tone: "error", text: e.message }),
      },
    );
  };

  return (
    <div className="flex flex-col gap-2" data-testid="ctem-path-source-webhook-targets" data-integration={integration.id}>
      {hooks.length > 0 && (
        <ul className="flex flex-col gap-1" aria-label={t_i18n("Webhooks on GitHub")}>
          {hooks.map((hook) => {
            const line = deliveryLine(hook, t_i18n, intl);
            return (
              <li
                key={hook.hook_id}
                className="flex min-h-9 flex-wrap items-center gap-x-3 gap-y-1"
                data-testid="ctem-path-source-webhook-target-row"
                data-hook={hook.hook_id}
              >
                <span className="flex min-w-0 items-center gap-1.5">
                  <Icon name={hook.org ? "building-2" : "folder"} size={16} className="shrink-0 text-default-secondary" aria-hidden />
                  <span className="min-w-0 truncate font-medium" data-testid="ctem-path-source-webhook-target-name">
                    {hook.repo}
                  </span>
                  <span className="text-default-secondary">{hook.org ? t_i18n("Organization") : t_i18n("Repository")}</span>
                </span>
                <span
                  className={line.tone === "error" ? "text-feedback-error-primary" : "text-default-secondary"}
                  data-testid="ctem-path-source-webhook-target-delivery"
                >
                  {line.text}
                </span>
                <span className="ml-auto flex items-center gap-1">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={ping.isPending}
                    onClick={() =>
                      ping.mutate(
                        { integrationId: integration.id, hookId: hook.hook_id },
                        {
                          onSuccess: () => {
                            setMessage({ tone: "ok", text: t_i18n("GitHub sent a test delivery to {target}.", { target: hook.repo }) });
                            refresh();
                          },
                          onError: (e) => setMessage({ tone: "error", text: e.message }),
                        },
                      )
                    }
                    data-testid="ctem-path-source-webhook-ping"
                  >
                    {t_i18n("Send a test delivery")}
                  </Button>
                  <Button asChild variant="ghost" size="sm">
                    <a href={githubHookHref(hook)} target="_blank" rel="noreferrer" data-testid="ctem-path-source-webhook-target-open">
                      <Icon name="external-link" size={16} aria-hidden />
                      {t_i18n("Open on GitHub")}
                    </a>
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => setRemoving(hook)}
                    aria-label={`${t_i18n("Remove")}: ${hook.repo}`}
                    data-testid="ctem-path-source-webhook-target-remove"
                  >
                    <Icon name="trash-2" size={16} aria-hidden />
                    {t_i18n("Remove")}
                  </Button>
                </span>
              </li>
            );
          })}
        </ul>
      )}
      {showAdd && !adding && (
        <span>
          <Button ref={addRef} variant="secondary" size="sm" onClick={() => setAdding(true)} data-testid="ctem-path-source-webhook-add">
            <Icon name="plus" size={16} aria-hidden />
            {t_i18n("Add an organization or repository")}
          </Button>
        </span>
      )}
      {showAdd && adding && (
        <GitHubWebhookCreateForm
          integration={integration}
          scope={scope}
          onScope={setScope}
          target={target}
          onTarget={setTarget}
          onCreated={(text) => {
            setAdding(false);
            setMessage({ tone: "ok", text });
          }}
          onCancel={() => {
            setAdding(false);
            setTarget("");
          }}
        />
      )}
      {message && (
        <span
          className={message.tone === "error" ? "text-feedback-error-primary" : "text-default-secondary"}
          role={message.tone === "error" ? "alert" : "status"}
          data-testid="ctem-path-source-webhook-targets-message"
        >
          {message.text}
        </span>
      )}
      <ConfirmDialog
        open={!!removing}
        onOpenChange={(open) => {
          if (!open) setRemoving(null);
        }}
        title={t_i18n("Remove the webhook on {target}?", { target: removing?.repo ?? "" })}
        description={t_i18n(
          "The webhook is deleted on GitHub and its alerts stop reaching XTM One. The other organizations and repositories of {name} keep delivering.",
          { name: integration.name },
        )}
        confirmLabel={t_i18n("Remove the webhook")}
        onConfirm={confirmRemove}
      />
    </div>
  );
}
