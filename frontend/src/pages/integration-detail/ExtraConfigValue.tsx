// SPDX-License-Identifier: Apache-2.0

/**
 * One stored `extra_config` value of an integration, as the Configuration card reads it (#5207, Sam 12 Dec 2026:
 * "avoid raw json, a list proper with icon, translation of managed_webhooks"). No key is shown raw and no value as
 * raw JSON:
 * - `managed_webhooks` (the GitHub webhooks the platform created, #2822) is a list, one row per webhook: icon, target
 *   (repository, or organization with its chip), the subscribed events as chips with their catalog labels, what it
 *   feeds (the integration, or an assignment named), the creation day, then the GitHub hook id and the payload URL
 *   with its copy button (the shared CopyableUrl).
 * - any other key gets the catalog label, else its humanised name (snake_case to Sentence case), translated when the
 *   catalogs hold it; an array of scalars reads as chips, an object or an array of objects as a key-value list.
 * - an empty value (null, "", [], {}) renders nothing, the label included.
 */
// The design system has no webhook glyph (Sam asked for the webhook icon): lucide's, the folder count kept by moving
// EventTriggersCard to <Icon name="zap"> in the same change (no-direct-lucide-import.test.ts).
import { Webhook } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { useAssignment } from "@/hooks/api/useAssignmentApi";
import { useFormatter } from "@/i18n";
import { formatDayIntl } from "@/lib/relative-time";
import type { ManagedWebhook } from "@/types";
import { CopyableUrl } from "./CopyableUrl";
import { MANAGED_WEBHOOKS_KEY, humanizeConfigKey, isEmptyConfigValue } from "./extra-config-value";

function isManagedWebhook(value: unknown): value is ManagedWebhook {
  const v = value as Partial<ManagedWebhook> | null;
  return !!v && typeof v === "object" && v.hook_id !== undefined && typeof v.repo === "string";
}

function AssignmentName({ id }: { id: string }) {
  const { t_i18n } = useFormatter();
  const { data, isError } = useAssignment(id, { notFoundIsOrdinary: true });
  if (isError) return <span className="content-compact text-default-secondary">{t_i18n("Deleted assignment")}</span>;
  if (!data?.name) return null;
  return <span className="content-compact text-default-primary min-w-0 break-words" data-testid="managed-webhook-assignment">{data.name}</span>;
}

function ManagedWebhookItem({ hook, eventLabels }: { hook: ManagedWebhook; eventLabels: Readonly<Record<string, string>> }) {
  const { t_i18n, t_text, intl } = useFormatter();
  const events = (hook.events ?? []).filter(Boolean);
  return (
    <li className="flex items-start gap-2.5 rounded-sm border border-elevation-subtle-soft px-3 py-2" data-testid="managed-webhook-item" data-hook={hook.hook_id}>
      <Webhook className="mt-0.5 h-4 w-4 shrink-0 text-accent" aria-hidden />
      <div className="min-w-0 flex-1 space-y-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="content-base font-medium min-w-0 break-all" data-testid="managed-webhook-target">{hook.repo}</span>
          {hook.org && <Badge variant="secondary">{t_i18n("Organization")}</Badge>}
          <Badge variant="outline" data-testid="managed-webhook-feeds">
            {hook.target === "assignment" ? t_i18n("Assignment") : t_i18n("Integration")}
          </Badge>
          {hook.target === "assignment" && hook.assignment_id && <AssignmentName id={hook.assignment_id} />}
          {hook.created_at && (
            <span className="ml-auto shrink-0 content-caption text-default-secondary">
              {t_i18n("Created {date}", { date: formatDayIntl(intl, hook.created_at) })}
            </span>
          )}
        </div>
        {events.length > 0 && (
          <ul className="flex flex-wrap gap-1" aria-label={t_i18n("Events")}>
            {events.map((event) => (
              <li key={event}>
                <Badge variant="cyan" data-testid="managed-webhook-event">{t_text(eventLabels[event] ?? humanizeConfigKey(event))}</Badge>
              </li>
            ))}
          </ul>
        )}
        <div className="space-y-1">
          <div className="content-caption text-default-secondary font-mono-plex">{t_i18n("GitHub hook {id}", { id: String(hook.hook_id) })}</div>
          {hook.webhook_url && <CopyableUrl url={hook.webhook_url} />}
        </div>
      </div>
    </li>
  );
}

/** The GitHub webhooks of an integration, one row each; nothing when the list is empty. */
function ManagedWebhookList({ hooks, eventLabels = {} }: { hooks: readonly ManagedWebhook[]; eventLabels?: Readonly<Record<string, string>> }) {
  const { t_i18n } = useFormatter();
  if (hooks.length === 0) return null;
  return (
    <ul className="flex flex-col gap-2" aria-label={t_i18n("Managed webhooks")} data-testid="managed-webhook-list">
      {hooks.map((hook) => <ManagedWebhookItem key={hook.hook_id} hook={hook} eventLabels={eventLabels} />)}
    </ul>
  );
}

/** A value of any shape as words: chips for scalars, a key-value list for an object, never JSON. */
function StructuredValue({ value, depth = 0 }: { value: unknown; depth?: number }) {
  const { t_i18n, t_text } = useFormatter();
  if (isEmptyConfigValue(value)) return null;
  if (typeof value === "boolean") return <span className="content-base">{value ? t_i18n("Yes") : t_i18n("No")}</span>;
  if (typeof value === "string" || typeof value === "number" || typeof value === "bigint") {
    return <span className="content-base font-mono-plex break-all">{String(value)}</span>;
  }
  if (Array.isArray(value)) {
    const items = value.filter((v) => !isEmptyConfigValue(v));
    if (items.every((v) => typeof v !== "object")) {
      return (
        <ul className="flex flex-wrap gap-1" data-testid="extra-config-chips">
          {items.map((item, i) => (
            <li key={`${String(item)}-${i}`}>
              <Badge variant="secondary">{typeof item === "boolean" ? (item ? t_i18n("Yes") : t_i18n("No")) : String(item)}</Badge>
            </li>
          ))}
        </ul>
      );
    }
    return (
      <ul className="flex flex-col gap-2" data-testid="extra-config-records">
        {items.map((item, i) => (
          <li key={i} className="rounded-sm border border-elevation-subtle-soft px-3 py-2">
            <StructuredValue value={item} depth={depth + 1} />
          </li>
        ))}
      </ul>
    );
  }
  const entries = Object.entries(value as Record<string, unknown>).filter(([, v]) => !isEmptyConfigValue(v));
  return (
    <dl className="grid grid-cols-[minmax(0,max-content)_minmax(0,1fr)] gap-x-3 gap-y-1" data-testid="extra-config-record">
      {entries.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="content-compact text-default-secondary">{t_text(humanizeConfigKey(k))}</dt>
          <dd className="min-w-0"><StructuredValue value={v} depth={depth + 1} /></dd>
        </div>
      ))}
    </dl>
  );
}

/**
 * One `extra_config` entry of the read view: its label and its value, or nothing when the value is empty.
 * `catalogLabel` is the label the provider catalog declares for the key, when it declares one.
 */
export function ExtraConfigField({
  configKey,
  value,
  catalogLabel,
  eventLabels = {},
}: {
  configKey: string;
  value: unknown;
  catalogLabel?: string;
  eventLabels?: Readonly<Record<string, string>>;
}) {
  const { t_i18n, t_text } = useFormatter();
  if (isEmptyConfigValue(value)) return null;
  const isWebhooks = configKey === MANAGED_WEBHOOKS_KEY && Array.isArray(value) && value.every(isManagedWebhook);
  const label = configKey === MANAGED_WEBHOOKS_KEY ? t_i18n("Managed webhooks") : t_text(catalogLabel || humanizeConfigKey(configKey));
  return (
    <div data-testid="extra-config-field" data-key={configKey}>
      <div className="content-compact text-default-secondary mb-1">{label}</div>
      {isWebhooks ? <ManagedWebhookList hooks={value as ManagedWebhook[]} eventLabels={eventLabels} /> : <StructuredValue value={value} />}
    </div>
  );
}
