// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Cases > Configuration > Response: the ticketing targets and their routing (#5153,
 * dev-docs/ctem-ticketing.md section 1bis). Anchor `ticketing-targets`, the slot lane D's Response tab
 * leaves for it (#5151); the fleet's read-only Ticketing capability row links here.
 *
 * - Targets: a name, the integration and where it files (a Jira project, a ServiceNow assignment group,
 *   a GitHub repository fixed or "the repository the finding is on"), the team whose cases it takes
 *   first, and its own sync settings (record type, labels, priority, status and field maps, assignee).
 * - Routing: the owning team's target, else the first ordered rule that holds (asset group, asset type,
 *   finding source), else the default target. One ticket per (case, target), never per asset.
 * - Migration: the single target of the CTEM case sync is the default target until another is chosen;
 *   nothing changes until a target or a rule is added.
 *
 * Read by every CTEM reader; administrators edit it, saved through PATCH with `ticketing` alone (the
 * backend checks every target on save and binds the fleets' Ticketing capability from them).
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SECTION_BAR_ANCHOR_CLASS } from "@/components/ui/section-index";
import { SettingsCard, SettingsField, SettingsFieldGrid, SettingsSaveBar, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { SettingsReadField, SettingsReadGrid } from "@/components/ui/settings-read-view";
import { useToast } from "@/components/ui/toast";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { useAssetGroups } from "@/hooks/api/useOrganizationAssetsApi";
import { useOrganizationContext, usePatchOrganizationContext } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import {
  LEGACY_TARGET_ID,
  TICKETING_PROJECT_ELEMENT,
  targetIdOf,
  ticketingSyncOf,
  type NamedTicketingTarget,
  type TicketingProfile,
  type TicketingRule,
} from "@/lib/organization-profile";
import { OrganizationTicketingSync } from "@/pages/settings/OrganizationTicketingSync";

/** The anchor the fleet's Ticketing row and the Response tab link to. */
const TICKETING_TARGETS_ANCHOR = "ticketing-targets";

/** The value of "no choice" in a picker. */
const NONE = "";

type Draft = Pick<TicketingProfile, "targets" | "rules" | "default_target">;

/** Where a target files, by its repository mode. @i18n-keys */
const REPOSITORY_MODE_LABELS = {
  fixed: "This repository",
  finding: "The repository the finding is on",
} as const satisfies Record<NamedTicketingTarget["repository_mode"], string>;

/** The info bubble of each field, the same text in read and edit mode. @i18n-keys */
const FIELD_INFO = {
  where: "Where the target files its tickets: a Jira project key, a ServiceNow assignment group, or a GitHub repository. Example: INFRA. Checked on save.",
  owner_group: "The team whose cases this target takes before any rule. Example: Infrastructure. Empty: only the rules and the default send cases here.",
  rules: "Read in order for each affected asset that no team's target takes: the first rule whose every condition holds sends the asset to its target. Example: asset group Servers to the Infrastructure target.",
  default_target: "The target of an asset no team's target and no rule takes. Example: the Security team's Jira project. Empty: the first target.",
} as const;

/** The legacy single target, shown as a named one so it can be the default and a rule's target. */
function legacyTarget(ticketing: TicketingProfile, name: string): NamedTicketingTarget | null {
  if (!ticketing.integration.trim() || (ticketing.targets ?? []).some((t) => t.id === LEGACY_TARGET_ID)) return null;
  return { id: LEGACY_TARGET_ID, name, integration: ticketing.integration, project: ticketing.project, repository_mode: "fixed", repository: "", owner_group: "" };
}

/** A draft as saved: blank target names named from their id, rules with no condition or target dropped. */
function cleanDraft(draft: Draft): Draft {
  const targets = (draft.targets ?? []).map((t) => ({ ...t, name: t.name.trim() || t.id, project: t.project.trim(), repository: t.repository.trim() }));
  const ids = new Set([LEGACY_TARGET_ID, ...targets.map((t) => t.id)]);
  const rules = (draft.rules ?? [])
    .map((r) => ({ ...r, asset_type: r.asset_type.trim(), finding_source: r.finding_source.trim() }))
    .filter((r) => ids.has(r.target) && (r.asset_group || r.asset_type || r.finding_source));
  return { targets, rules, default_target: draft.default_target ?? "" };
}

/** The 422 of a refused save, as one sentence: the backend's `{field, message}` or its text. */
function refusalText(error: unknown, fallback: string): string {
  const detail = (error as { detail?: unknown } | null)?.detail;
  if (detail && typeof detail === "object" && typeof (detail as { message?: unknown }).message === "string") return (detail as { message: string }).message;
  if (typeof detail === "string") return detail;
  return fallback;
}

export function TicketingTargetsSection({ id = TICKETING_TARGETS_ANCHOR }: { id?: string }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const { data: context } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const { data: integrations = [] } = useIntegrations();
  const { data: groups = [] } = useGroups();
  const assetGroups = useAssetGroups({ throwOnError: false }).data?.items ?? [];
  const [draft, setDraft] = useState<Draft | null>(null);
  const [openSync, setOpenSync] = useState<string | null>(null);

  const ticketing: TicketingProfile = context?.profile.ticketing ?? { integration: "", project: "" };
  const stored: Draft = { targets: ticketing.targets ?? [], rules: ticketing.rules ?? [], default_target: ticketing.default_target ?? "" };
  const current = draft ?? stored;
  const legacy = legacyTarget(ticketing, t_i18n("CTEM case sync target"));
  const targets = [...(legacy ? [legacy] : []), ...(current.targets ?? [])];
  const ticketingIntegrations = integrations.filter((i) => i.provider in TICKETING_PROJECT_ELEMENT);
  const integrationOf = (value: string) => ticketingIntegrations.find((i) => i.id === value || i.provider === value);
  const providerOf = (value: string) => integrationOf(value)?.provider ?? "";
  const targetName = (targetId: string) => targets.find((t) => t.id === targetId)?.name || targetId;
  const groupName = (groupId: string) => groups.find((g) => g.id === groupId)?.name ?? groupId;
  const assetGroupName = (groupId: string) => assetGroups.find((g) => g.id === groupId)?.name ?? groupId;
  const defaultId = current.default_target || targets[0]?.id || "";
  const dirty = draft !== null && JSON.stringify(cleanDraft(draft)) !== JSON.stringify(cleanDraft(stored));

  const where = (t: NamedTicketingTarget) => {
    if (providerOf(t.integration) === "github") return t.repository_mode === "finding" ? t_i18n(REPOSITORY_MODE_LABELS.finding) : t.repository;
    return t.project;
  };

  const setTarget = (index: number, patch: Partial<NamedTicketingTarget>) =>
    setDraft({ ...current, targets: (current.targets ?? []).map((t, i) => (i === index ? { ...t, ...patch } : t)) });
  const addTarget = () => {
    const taken = targets.map((t) => t.id);
    const next: NamedTicketingTarget = { id: targetIdOf(t_i18n("Target"), taken), name: "", integration: "", project: "", repository_mode: "fixed", repository: "", owner_group: "" };
    setDraft({ ...current, targets: [...(current.targets ?? []), next] });
  };
  const removeTarget = (index: number) => {
    const removed = (current.targets ?? [])[index];
    setDraft({
      targets: (current.targets ?? []).filter((_, i) => i !== index),
      rules: (current.rules ?? []).filter((r) => r.target !== removed?.id),
      default_target: current.default_target === removed?.id ? "" : current.default_target,
    });
  };
  const setRule = (index: number, patch: Partial<TicketingRule>) =>
    setDraft({ ...current, rules: (current.rules ?? []).map((r, i) => (i === index ? { ...r, ...patch } : r)) });
  const moveRule = (index: number, by: -1 | 1) => {
    const rules = [...(current.rules ?? [])];
    const [rule] = rules.splice(index, 1);
    rules.splice(index + by, 0, rule);
    setDraft({ ...current, rules });
  };
  const addRule = () =>
    setDraft({ ...current, rules: [...(current.rules ?? []), { target: targets[0]?.id ?? "", asset_group: "", asset_type: "", finding_source: "" }] });
  const removeRule = (index: number) => setDraft({ ...current, rules: (current.rules ?? []).filter((_, i) => i !== index) });

  const onSave = () => {
    if (!context || draft === null) return;
    const cleaned = cleanDraft(draft);
    save.mutate(
      { fields: { ticketing: { ...ticketing, ...cleaned } }, based_on_version: context.version ?? null },
      {
        onSuccess: () => {
          setDraft(null);
          setOpenSync(null);
          toast({ title: t_i18n("Ticketing targets saved. The next case sync routes the open cases."), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("Ticketing targets were not saved"), description: refusalText(err, err.message), variant: "error" }),
      },
    );
  };

  const ruleLine = (rule: TicketingRule) => {
    const conditions = [
      rule.asset_group && t_i18n("asset group {name}", { name: assetGroupName(rule.asset_group) }),
      rule.asset_type && t_i18n("asset type {type}", { type: rule.asset_type }),
      rule.finding_source && t_i18n("finding source {source}", { source: rule.finding_source }),
    ].filter(Boolean) as string[];
    return t_i18n("{conditions}: {target}", { conditions: conditions.join(" · "), target: targetName(rule.target) });
  };

  const readView = (
    <div className="space-y-4" data-testid="ctem-ticketing-targets.read">
      {targets.length === 0 ? (
        <p className="text-default-secondary">{t_i18n("No ticketing target: cases stay in XTM One. Add a target to open their tickets in Jira, ServiceNow or GitHub.")}</p>
      ) : (
        <ul className="space-y-2" data-testid="ctem-ticketing-targets.list">
          {targets.map((t) => (
            <li key={t.id} className="rounded-sm border border-elevation-subtle px-3 py-2" data-testid={`ctem-ticketing-targets.target-${t.id}`}>
              <SettingsReadGrid>
                <SettingsReadField label={t_i18n("Target")} value={t.id === defaultId ? t_i18n("{name} (default)", { name: t.name || t.id }) : t.name || t.id} />
                <SettingsReadField label={t_i18n("Integration")} value={integrationOf(t.integration)?.name ?? t.integration} />
                <SettingsReadField label={t_i18n("Files in")} info={t_i18n(FIELD_INFO.where)} value={where(t)} />
                <SettingsReadField label={t_i18n("Owning team")} info={t_i18n(FIELD_INFO.owner_group)} value={t.owner_group ? groupName(t.owner_group) : t_i18n("None")} />
              </SettingsReadGrid>
            </li>
          ))}
        </ul>
      )}
      <SettingsReadGrid>
        <SettingsReadField
          label={t_i18n("Ticket routing")}
          info={t_i18n(FIELD_INFO.rules)}
          wide
          value={
            (current.rules ?? []).length > 0 ? (
              <ol className="list-decimal space-y-1 ps-5" data-testid="ctem-ticketing-targets.rules">
                {(current.rules ?? []).map((rule, index) => (
                  <li key={`${rule.target}-${index}`}>{ruleLine(rule)}</li>
                ))}
              </ol>
            ) : (
              t_i18n("No rule: each asset goes to its team's target, else to the default target.")
            )
          }
        />
      </SettingsReadGrid>
    </div>
  );

  const editTargets = (current.targets ?? []).map((t, index) => {
    const fieldId = `ctem-ticketing-target-${index}`;
    const provider = providerOf(t.integration);
    const github = provider === "github";
    return (
      <li key={t.id} className="space-y-3 rounded-sm border border-elevation-subtle p-3" data-testid={`ctem-ticketing-targets.edit-${t.id}`}>
        <SettingsFieldGrid>
          <SettingsField id={`${fieldId}-name`} label={t_i18n("Name")}>
            <Input
              id={`${fieldId}-name`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-name`)}
              placeholder={t_i18n("Infrastructure")}
              value={t.name}
              onChange={(e) => setTarget(index, { name: e.target.value })}
            />
          </SettingsField>
          <SettingsField id={`${fieldId}-integration`} label={t_i18n("Integration")}>
            <SearchableSelect
              id={`${fieldId}-integration`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-integration`)}
              searchable="auto"
              options={ticketingIntegrations.map((i) => ({ value: i.id, label: i.name }))}
              value={t.integration}
              onValueChange={(value) => setTarget(index, { integration: value, project: "", repository: "" })}
            />
          </SettingsField>
          {github ? (
            <>
              <SettingsField id={`${fieldId}-mode`} label={t_i18n("Files in")} info={t_i18n(FIELD_INFO.where)}>
                <SearchableSelect
                  id={`${fieldId}-mode`}
                  aria-labelledby={settingsFieldLabelId(`${fieldId}-mode`)}
                  sort={false}
                  options={(Object.keys(REPOSITORY_MODE_LABELS) as NamedTicketingTarget["repository_mode"][]).map((value) => ({ value, label: t_i18n(REPOSITORY_MODE_LABELS[value]) }))}
                  value={t.repository_mode}
                  onValueChange={(value) => setTarget(index, { repository_mode: value as NamedTicketingTarget["repository_mode"] })}
                />
              </SettingsField>
              {t.repository_mode === "fixed" && (
                <SettingsField id={`${fieldId}-repository`} label={t_i18n("Repository")} helper={t_i18n("owner/name")}>
                  <Input
                    id={`${fieldId}-repository`}
                    aria-labelledby={settingsFieldLabelId(`${fieldId}-repository`)}
                    aria-describedby={settingsFieldHintId(`${fieldId}-repository`)}
                    placeholder="acme/infra"
                    value={t.repository}
                    onChange={(e) => setTarget(index, { repository: e.target.value })}
                  />
                </SettingsField>
              )}
            </>
          ) : (
            <SettingsField id={`${fieldId}-project`} label={t_i18n("Files in")} info={t_i18n(FIELD_INFO.where)}>
              <Input
                id={`${fieldId}-project`}
                aria-labelledby={settingsFieldLabelId(`${fieldId}-project`)}
                placeholder="INFRA"
                value={t.project}
                onChange={(e) => setTarget(index, { project: e.target.value })}
              />
            </SettingsField>
          )}
          <SettingsField id={`${fieldId}-owner`} label={t_i18n("Owning team")} info={t_i18n(FIELD_INFO.owner_group)}>
            <SearchableSelect
              id={`${fieldId}-owner`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-owner`)}
              searchable="auto"
              pinned={[{ value: NONE, label: t_i18n("None") }]}
              options={groups.map((g) => ({ value: g.id, label: g.name }))}
              value={t.owner_group}
              onValueChange={(value) => setTarget(index, { owner_group: value })}
            />
          </SettingsField>
        </SettingsFieldGrid>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="secondary" onClick={() => setOpenSync(openSync === t.id ? null : t.id)} aria-expanded={openSync === t.id}>
            {t_i18n("Sync settings")}
          </Button>
          <Button type="button" variant="ghost" onClick={() => removeTarget(index)} data-testid={`ctem-ticketing-targets.remove-${t.id}`}>
            <Icon name="trash-2" size={16} aria-hidden /> {t_i18n("Remove target")}
          </Button>
        </div>
        {openSync === t.id && (
          <OrganizationTicketingSync
            idPrefix={`${fieldId}-sync`}
            sync={ticketingSyncOf(t.sync)}
            provider={provider}
            editing
            onChange={(sync) => setTarget(index, { sync })}
            target={{ integration: t.integration, project: t.project }}
          />
        )}
      </li>
    );
  });

  const editRules = (current.rules ?? []).map((rule, index) => {
    const fieldId = `ctem-ticketing-rule-${index}`;
    const last = (current.rules ?? []).length - 1;
    return (
      <li key={`${fieldId}`} className="space-y-3 rounded-sm border border-elevation-subtle p-3" data-testid={`ctem-ticketing-targets.rule-${index}`}>
        <SettingsFieldGrid>
          <SettingsField id={`${fieldId}-group`} label={t_i18n("Asset group")}>
            <SearchableSelect
              id={`${fieldId}-group`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-group`)}
              searchable="auto"
              pinned={[{ value: NONE, label: t_i18n("Any") }]}
              options={assetGroups.map((g) => ({ value: g.id, label: g.name }))}
              value={rule.asset_group}
              onValueChange={(value) => setRule(index, { asset_group: value })}
            />
          </SettingsField>
          <SettingsField id={`${fieldId}-type`} label={t_i18n("Asset type")}>
            <Input id={`${fieldId}-type`} aria-labelledby={settingsFieldLabelId(`${fieldId}-type`)} placeholder="host" value={rule.asset_type} onChange={(e) => setRule(index, { asset_type: e.target.value })} />
          </SettingsField>
          <SettingsField id={`${fieldId}-source`} label={t_i18n("Finding source")}>
            <Input id={`${fieldId}-source`} aria-labelledby={settingsFieldLabelId(`${fieldId}-source`)} placeholder="tenable" value={rule.finding_source} onChange={(e) => setRule(index, { finding_source: e.target.value })} />
          </SettingsField>
          <SettingsField id={`${fieldId}-target`} label={t_i18n("Target")}>
            <SearchableSelect
              id={`${fieldId}-target`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-target`)}
              sort={false}
              options={targets.map((t) => ({ value: t.id, label: t.name || t.id }))}
              value={rule.target}
              onValueChange={(value) => setRule(index, { target: value })}
            />
          </SettingsField>
        </SettingsFieldGrid>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="ghost" disabled={index === 0} onClick={() => moveRule(index, -1)}>
            {t_i18n("Move up")}
          </Button>
          <Button type="button" variant="ghost" disabled={index === last} onClick={() => moveRule(index, 1)}>
            {t_i18n("Move down")}
          </Button>
          <Button type="button" variant="ghost" onClick={() => removeRule(index)}>
            <Icon name="trash-2" size={16} aria-hidden /> {t_i18n("Remove rule")}
          </Button>
        </div>
      </li>
    );
  });

  const editView = (
    <div className="space-y-4" data-testid="ctem-ticketing-targets.form">
      {legacy && (
        <p className="text-default-secondary" data-testid="ctem-ticketing-targets.legacy">
          {t_i18n("The CTEM case sync target is kept as a target: change it in the CTEM case sync card.")}
        </p>
      )}
      <ul className="space-y-3">{editTargets}</ul>
      <Button type="button" variant="secondary" onClick={addTarget} data-testid="ctem-ticketing-targets.add-target">
        <Icon name="plus" size={16} aria-hidden /> {t_i18n("Add target")}
      </Button>
      <SettingsFieldGrid>
        <SettingsField id="ctem-ticketing-default" label={t_i18n("Default target")} info={t_i18n(FIELD_INFO.default_target)}>
          <SearchableSelect
            id="ctem-ticketing-default"
            aria-labelledby={settingsFieldLabelId("ctem-ticketing-default")}
            sort={false}
            pinned={[{ value: NONE, label: t_i18n("The first target") }]}
            options={targets.map((t) => ({ value: t.id, label: t.name || t.id }))}
            value={current.default_target ?? ""}
            onValueChange={(value) => setDraft({ ...current, default_target: value })}
          />
        </SettingsField>
      </SettingsFieldGrid>
      <div className="space-y-2">
        <p className="font-medium">{t_i18n("Ticket routing")}</p>
        <p className="text-default-secondary">{t_i18n(FIELD_INFO.rules)}</p>
        <ol className="space-y-3">{editRules}</ol>
        <Button type="button" variant="secondary" disabled={targets.length === 0} onClick={addRule} data-testid="ctem-ticketing-targets.add-rule">
          <Icon name="plus" size={16} aria-hidden /> {t_i18n("Add rule")}
        </Button>
      </div>
      <SettingsSaveBar dirty={dirty} saving={save.isPending} saveDisabled={!dirty} onSave={onSave} onCancel={() => { setDraft(null); setOpenSync(null); }} />
    </div>
  );

  return (
    <SettingsCard
      id={id}
      className={SECTION_BAR_ANCHOR_CLASS}
      data-anchor="card"
      tabIndex={-1}
      data-testid="ctem-ticketing-targets"
      icon={({ className }: { className?: string }) => <Icon name="clipboard-list" size={16} className={className} aria-hidden />}
      title={t_i18n("Ticketing targets")}
      description={t_i18n("Where case tickets are opened, one ticket per case and target: the owning team's target first, then the rules in order, then the default target.")}
      action={
        isAdmin && draft === null ? (
          <Button variant="secondary" className="gap-1.5" disabled={!context} onClick={() => setDraft(stored)} data-testid="ctem-ticketing-targets.edit">
            <Icon name="pencil" size={16} aria-hidden /> {t_i18n("Edit")}
          </Button>
        ) : undefined
      }
    >
      {draft === null ? readView : editView}
    </SettingsCard>
  );
}
