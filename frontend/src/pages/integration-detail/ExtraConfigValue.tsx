// SPDX-License-Identifier: Apache-2.0

/**
 * One stored `extra_config` value of an integration, as the Configuration card reads it (#5207, Sam 12 Dec 2026:
 * "avoid raw json, a list proper with icon, translation of managed_webhooks"). No key is shown raw and no value as
 * raw JSON:
 * - `managed_webhooks` (the GitHub webhooks the platform created, #2822) is a list drawn with the shared, read-only
 *   ManagedWebhookRow (UX round 1 B1 on #5214): target, scope, one meta line (events as words, what it feeds, age),
 *   the assignment named and linked, Open on GitHub. Shown only where the Webhooks card does not list them already
 *   (a viewer, an integration not connected: ConfigTab hides the key otherwise).
 * - any other key gets the catalog label, else its humanised name (snake_case to Sentence case), translated when the
 *   catalogs hold it; an array of scalars reads as chips, an object or an array of objects as a key-value list.
 * - an empty value (null, "", [], {}) renders nothing, the label included.
 */
import { Badge } from "@/components/ui/badge";
import { ManagedWebhookAssignment } from "@/components/integrations/ManagedWebhookAssignment";
import { ManagedWebhookRow, managedWebhookMeta } from "@/components/integrations/ManagedWebhookRow";
import { useFormatter } from "@/i18n";
import type { ManagedWebhook } from "@/types";
import { MANAGED_WEBHOOKS_KEY, humanizeConfigKey, isEmptyConfigValue } from "./extra-config-value";

function isManagedWebhook(value: unknown): value is ManagedWebhook {
  const v = value as Partial<ManagedWebhook> | null;
  return !!v && typeof v === "object" && v.hook_id !== undefined && typeof v.repo === "string";
}

/** The GitHub webhooks of an integration, one shared read-only row each; nothing when the list is empty. */
function ManagedWebhookList({ hooks, eventLabels = {} }: { hooks: readonly ManagedWebhook[]; eventLabels?: Readonly<Record<string, string>> }) {
  const { t_i18n, t_text, intl } = useFormatter();
  if (hooks.length === 0) return null;
  return (
    <ul className="flex flex-col gap-1" aria-label={t_i18n("Managed webhooks")} data-testid="managed-webhook-list">
      {hooks.map((hook) => (
        <ManagedWebhookRow
          key={hook.hook_id}
          hook={hook}
          meta={managedWebhookMeta(hook, eventLabels, { t_i18n, t_text, intl })}
          assignment={hook.target === "assignment" && hook.assignment_id ? <ManagedWebhookAssignment id={hook.assignment_id} /> : undefined}
        />
      ))}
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
    <dl className="grid grid-cols-[minmax(0,max-content)_minmax(0,1fr)] items-baseline gap-x-3 gap-y-1" data-testid="extra-config-record">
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
