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
import { useCtemSignalPaths } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { ASSET_CATEGORY_LABELS } from "@/lib/asset-taxonomy";
import { formatList } from "@/lib/format-list";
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
import { BUILT_IN_SIGNAL_SOURCE_LABEL } from "@/components/ui/source-badge";
import { signalProviderName } from "@/pages/xtm-one/ctem/loop/SignalLoopTrace";

/** The anchor the fleet's Ticketing row and the Response tab link to. */
const TICKETING_TARGETS_ANCHOR = "ticketing-targets";

/**
 * The value of "no choice" in a picker: a non-empty sentinel, so the pinned label ("None", "Any", "The first
 * target") shows in the field instead of a blank box (UX r1 B6 of #5199); stored as "".
 */
const NONE = "__none__";
const toPicker = (value: string | undefined) => value || NONE;
const fromPicker = (value: string) => (value === NONE ? "" : value);

type Draft = Pick<TicketingProfile, "targets" | "rules" | "default_target">;

/** Where a target files, by its repository mode. @i18n-keys */
const REPOSITORY_MODE_LABELS = {
  fixed: "This repository",
  finding: "The repository the finding is on",
} as const satisfies Record<NamedTicketingTarget["repository_mode"], string>;

/** The info bubble of each field, the same text in read and edit mode. @i18n-keys */
const FIELD_INFO = {
  name: "What the teams call this target, shown in the rules and on the case. Example: Infrastructure. Required.",
  integration: "The connected Jira, ServiceNow or GitHub integration this target files through. Example: the IT team's Jira. A target without one is refused on save.",
  where: "Where the target files its tickets: a Jira project key, a ServiceNow assignment group, or a GitHub repository. Example: INFRA. Checked on save.",
  repository: "The GitHub repository the issues are opened in, as owner/name. Example: acme/infra. Required in this mode.",
  owner_group: "The team whose cases this target takes before any rule. Example: Infrastructure. Empty: only the rules and the default send cases here.",
  asset_group: "Only an affected asset of this asset group matches. Example: Servers. Any: every asset group.",
  asset_type: "Only an affected asset of this type matches. Example: Host. Any: every type.",
  finding_source: "Only an asset whose finding came from this source matches. Example: Tenable. Any: every source.",
  rule_target: "The target that opens the ticket for the assets this rule takes. Example: Infrastructure.",
  rules: "Read in order for each affected asset that no team's target takes: the first rule whose every condition holds sends the asset to its target. Example: asset group Servers to the Infrastructure target.",
  default_target: "The target of an asset no team's target and no rule takes. Example: the Security team's Jira project. Empty: the first target.",
} as const;

/** The help line of each field, always visible under it. @i18n-keys */
const FIELD_HELPER = {
  name: "The name the rules and the case show.",
  integration: "The integration that files this target's tickets.",
  where: "A Jira project key, a ServiceNow group, or a GitHub repository.",
  where_github: "One fixed repository, or the repository each finding is on.",
  repository: "owner/name",
  owner_group: "The team whose cases come here first.",
  asset_group: "The rule holds for an asset of this group.",
  asset_type: "The rule holds for an asset of this type.",
  finding_source: "The rule holds for a finding from this source.",
  rule_target: "Where the ticket of the matching assets is opened.",
  default_target: "Where an asset no team and no rule takes goes.",
} as const;

/** The legacy single target, shown as a named one so it can be the default and a rule's target. */
function legacyTarget(ticketing: TicketingProfile, name: string): NamedTicketingTarget | null {
  if (!ticketing.integration.trim() || (ticketing.targets ?? []).some((t) => t.id === LEGACY_TARGET_ID)) return null;
  return { id: LEGACY_TARGET_ID, name, integration: ticketing.integration, project: ticketing.project, repository_mode: "fixed", repository: "", owner_group: "" };
}

/**
 * A draft as saved: names and keys trimmed, rules with no condition or target dropped. A blank name is
 * never filled from the internal id (UX r2 B3 of #5199): the save refuses it inline first.
 */
function cleanDraft(draft: Draft): Draft {
  const targets = (draft.targets ?? []).map((t) => ({ ...t, name: t.name.trim(), project: t.project.trim(), repository: t.repository.trim() }));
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
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const { data: signalPaths } = useCtemSignalPaths();
  const { data: context } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const { data: integrations = [] } = useIntegrations();
  const { data: groups = [], isSuccess: groupsLoaded } = useGroups();
  const assetGroupsQuery = useAssetGroups({ throwOnError: false });
  const assetGroups = assetGroupsQuery.data?.items ?? [];
  const [draft, setDraft] = useState<Draft | null>(null);
  const [openSync, setOpenSync] = useState<string | null>(null);
  // Set by a refused save: the inline errors show from then on (UX r2 B3 of #5199).
  const [checked, setChecked] = useState(false);

  const ticketing: TicketingProfile = context?.profile.ticketing ?? { integration: "", project: "" };
  const stored: Draft = { targets: ticketing.targets ?? [], rules: ticketing.rules ?? [], default_target: ticketing.default_target ?? "" };
  const current = draft ?? stored;
  const legacy = legacyTarget(ticketing, t_i18n("CTEM case sync target"));
  const targets = [...(legacy ? [legacy] : []), ...(current.targets ?? [])];
  const ticketingIntegrations = integrations.filter((i) => i.provider in TICKETING_PROJECT_ELEMENT);
  const integrationOf = (value: string) => ticketingIntegrations.find((i) => i.id === value || i.provider === value);
  const providerOf = (value: string) => integrationOf(value)?.provider ?? "";
  // A deleted integration, team, asset group or target reads as a named state, never its id (UX r1 B8 of #5199).
  // A target with no name yet reads "Target N", never its internal id (UX r2 B3 of #5199).
  const targetLabel = (t: NamedTicketingTarget) => t.name.trim() || t_i18n("Target {position}", { position: targets.indexOf(t) + 1 });
  const targetName = (targetId: string) => {
    const found = targets.find((t) => t.id === targetId);
    return found ? targetLabel(found) : t_i18n("Deleted target");
  };
  // A stored team or asset group the lists no longer hold stays chosen in edit, named as in read mode (UX r2 B1 of #5199).
  const deletedOption = (value: string, known: boolean, label: string) => (value && known ? [{ value, label }] : []);
  const teamGone = (groupId: string) => groupsLoaded && !groups.some((g) => g.id === groupId);
  const assetGroupGone = (groupId: string) => assetGroupsQuery.isSuccess && !assetGroups.some((g) => g.id === groupId);
  const integrationName = (value: string) => integrationOf(value)?.name ?? t_i18n("Integration no longer available");
  const groupName = (groupId: string) => groups.find((g) => g.id === groupId)?.name ?? t_i18n("Deleted team");
  const assetGroupName = (groupId: string) => assetGroups.find((g) => g.id === groupId)?.name ?? t_i18n("Deleted asset group");
  const assetTypeName = (type: string) =>
    type in ASSET_CATEGORY_LABELS ? t_i18n(ASSET_CATEGORY_LABELS[type as keyof typeof ASSET_CATEGORY_LABELS]) : type;
  const help = (key: keyof typeof FIELD_HELPER & keyof typeof FIELD_INFO) => ({ helper: t_i18n(FIELD_HELPER[key]), info: t_i18n(FIELD_INFO[key]) });
  // The pickers of a rule (UX r1 B5 of #5199): the known asset types and finding sources, never free text;
  // a stored value the lists no longer hold stays chosen.
  const assetTypeOptions = (current: string) => {
    const keys = (Object.keys(ASSET_CATEGORY_LABELS) as (keyof typeof ASSET_CATEGORY_LABELS)[]).filter((k) => k !== "generic_asset");
    const options = keys.map((k) => ({ value: k, label: t_i18n(ASSET_CATEGORY_LABELS[k]) }));
    return current && !keys.includes(current as (typeof keys)[number]) ? [...options, { value: current, label: current }] : options;
  };
  const sourceOptions = (current: string) => {
    const providers = new Set<string>(Object.keys(BUILT_IN_SIGNAL_SOURCE_LABEL));
    for (const path of signalPaths?.paths ?? []) for (const s of path.sources ?? []) providers.add(s.provider);
    if (current) providers.add(current);
    return [...providers].map((p) => ({ value: p, label: signalProviderName(p, t_i18n) }));
  };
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
    const next: NamedTicketingTarget = { id: targetIdOf("target", taken), name: "", integration: "", project: "", repository_mode: "fixed", repository: "", owner_group: "" };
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

  const unnamed = (t: NamedTicketingTarget) => t.name.trim() === "";
  const onSave = () => {
    if (!context || draft === null) return;
    if ((draft.targets ?? []).some(unnamed)) {
      setChecked(true);
      return;
    }
    const cleaned = cleanDraft(draft);
    save.mutate(
      { fields: { ticketing: { ...ticketing, ...cleaned } }, based_on_version: context.version ?? null },
      {
        onSuccess: () => {
          setDraft(null);
          setOpenSync(null);
          setChecked(false);
          toast({ title: t_i18n("Ticketing targets saved. The next case sync routes the open cases."), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("Ticketing targets were not saved"), description: refusalText(err, err.message), variant: "error" }),
      },
    );
  };

  const ruleLine = (rule: TicketingRule) => {
    const conditions = [
      rule.asset_group && t_i18n("asset group {name}", { name: assetGroupName(rule.asset_group) }),
      rule.asset_type && t_i18n("asset type {type}", { type: assetTypeName(rule.asset_type) }),
      rule.finding_source && t_i18n("finding source {source}", { source: signalProviderName(rule.finding_source, t_i18n) }),
    ].filter(Boolean) as string[];
    // Sentence case: the line starts with a capital (UX r2 A3 of #5199).
    const joined = formatList(conditions, intl.locale);
    const sentence = joined.charAt(0).toLocaleUpperCase(intl.locale) + joined.slice(1);
    return t_i18n("{conditions}: {target}", { conditions: sentence, target: targetName(rule.target) });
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
                <SettingsReadField label={t_i18n("Name")} info={t_i18n(FIELD_INFO.name)} value={t.id === defaultId ? t_i18n("{name} (default)", { name: targetLabel(t) }) : targetLabel(t)} />
                <SettingsReadField label={t_i18n("Integration")} info={t_i18n(FIELD_INFO.integration)} value={integrationName(t.integration)} />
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
          <SettingsField
            id={`${fieldId}-name`}
            label={t_i18n("Name")}
            required
            error={checked && unnamed(t) ? t_i18n("Name the target.") : undefined}
            {...help("name")}
          >
            <Input
              id={`${fieldId}-name`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-name`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-name`)}
              aria-invalid={checked && unnamed(t) ? true : undefined}
              placeholder={t_i18n("Infrastructure")}
              value={t.name}
              onChange={(e) => setTarget(index, { name: e.target.value })}
            />
          </SettingsField>
          <SettingsField id={`${fieldId}-integration`} label={t_i18n("Integration")} {...help("integration")}>
            <SearchableSelect
              id={`${fieldId}-integration`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-integration`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-integration`)}
              searchable="auto"
              placeholder={t_i18n("Choose an integration")}
              options={[
                ...ticketingIntegrations.map((i) => ({ value: i.id, label: i.name })),
                // A target whose integration was deleted keeps it chosen, named as such (UX r1 B8).
                ...(t.integration && !integrationOf(t.integration) ? [{ value: t.integration, label: t_i18n("Integration no longer available") }] : []),
              ]}
              value={t.integration}
              onValueChange={(value) => setTarget(index, { integration: value, project: "", repository: "" })}
            />
          </SettingsField>
          {github ? (
            <>
              <SettingsField id={`${fieldId}-mode`} label={t_i18n("Files in")} helper={t_i18n(FIELD_HELPER.where_github)} info={t_i18n(FIELD_INFO.where)}>
                <SearchableSelect
                  id={`${fieldId}-mode`}
                  aria-labelledby={settingsFieldLabelId(`${fieldId}-mode`)}
                  aria-describedby={settingsFieldHintId(`${fieldId}-mode`)}
                  sort={false}
                  options={(Object.keys(REPOSITORY_MODE_LABELS) as NamedTicketingTarget["repository_mode"][]).map((value) => ({ value, label: t_i18n(REPOSITORY_MODE_LABELS[value]) }))}
                  value={t.repository_mode}
                  onValueChange={(value) => setTarget(index, { repository_mode: value as NamedTicketingTarget["repository_mode"] })}
                />
              </SettingsField>
              {t.repository_mode === "fixed" && (
                <SettingsField id={`${fieldId}-repository`} label={t_i18n("Repository")} {...help("repository")}>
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
            <SettingsField id={`${fieldId}-project`} label={t_i18n("Files in")} {...help("where")}>
              <Input
                id={`${fieldId}-project`}
                aria-labelledby={settingsFieldLabelId(`${fieldId}-project`)}
                aria-describedby={settingsFieldHintId(`${fieldId}-project`)}
                placeholder="INFRA"
                value={t.project}
                onChange={(e) => setTarget(index, { project: e.target.value })}
              />
            </SettingsField>
          )}
          <SettingsField id={`${fieldId}-owner`} label={t_i18n("Owning team")} {...help("owner_group")}>
            <SearchableSelect
              id={`${fieldId}-owner`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-owner`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-owner`)}
              searchable="auto"
              pinned={[{ value: NONE, label: t_i18n("None") }]}
              options={[...groups.map((g) => ({ value: g.id, label: g.name })), ...deletedOption(t.owner_group, teamGone(t.owner_group), t_i18n("Deleted team"))]}
              value={toPicker(t.owner_group)}
              onValueChange={(value) => setTarget(index, { owner_group: fromPicker(value) })}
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
        <p className="font-medium">{t_i18n("Rule {position}", { position: index + 1 })}</p>
        <SettingsFieldGrid>
          <SettingsField id={`${fieldId}-group`} label={t_i18n("Asset group")} {...help("asset_group")}>
            <SearchableSelect
              id={`${fieldId}-group`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-group`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-group`)}
              searchable="auto"
              pinned={[{ value: NONE, label: t_i18n("Any") }]}
              options={[
                ...assetGroups.map((g) => ({ value: g.id, label: g.name })),
                ...deletedOption(rule.asset_group, assetGroupGone(rule.asset_group), t_i18n("Deleted asset group")),
              ]}
              value={toPicker(rule.asset_group)}
              onValueChange={(value) => setRule(index, { asset_group: fromPicker(value) })}
            />
          </SettingsField>
          <SettingsField id={`${fieldId}-type`} label={t_i18n("Asset type")} {...help("asset_type")}>
            <SearchableSelect
              id={`${fieldId}-type`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-type`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-type`)}
              searchable="auto"
              pinned={[{ value: NONE, label: t_i18n("Any") }]}
              options={assetTypeOptions(rule.asset_type)}
              value={toPicker(rule.asset_type)}
              onValueChange={(value) => setRule(index, { asset_type: fromPicker(value) })}
            />
          </SettingsField>
          <SettingsField id={`${fieldId}-source`} label={t_i18n("Finding source")} {...help("finding_source")}>
            <SearchableSelect
              id={`${fieldId}-source`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-source`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-source`)}
              searchable="auto"
              pinned={[{ value: NONE, label: t_i18n("Any") }]}
              options={sourceOptions(rule.finding_source)}
              value={toPicker(rule.finding_source)}
              onValueChange={(value) => setRule(index, { finding_source: fromPicker(value) })}
            />
          </SettingsField>
          <SettingsField id={`${fieldId}-target`} label={t_i18n("Ticket target")} {...help("rule_target")}>
            <SearchableSelect
              id={`${fieldId}-target`}
              aria-labelledby={settingsFieldLabelId(`${fieldId}-target`)}
              aria-describedby={settingsFieldHintId(`${fieldId}-target`)}
              sort={false}
              placeholder={t_i18n("Choose a target")}
              options={targets.map((t) => ({ value: t.id, label: targetLabel(t) }))}
              value={rule.target}
              onValueChange={(value) => setRule(index, { target: value })}
            />
          </SettingsField>
        </SettingsFieldGrid>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="ghost" disabled={index === 0} onClick={() => moveRule(index, -1)} aria-label={t_i18n("Move rule {position} up", { position: index + 1 })}>
            {t_i18n("Move up")}
          </Button>
          <Button type="button" variant="ghost" disabled={index === last} onClick={() => moveRule(index, 1)} aria-label={t_i18n("Move rule {position} down", { position: index + 1 })}>
            {t_i18n("Move down")}
          </Button>
          <Button type="button" variant="ghost" onClick={() => removeRule(index)} aria-label={t_i18n("Remove rule {position}", { position: index + 1 })}>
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
      <div>
        <Button type="button" variant="secondary" onClick={addTarget} data-testid="ctem-ticketing-targets.add-target">
          <Icon name="plus" size={16} aria-hidden /> {t_i18n("Add target")}
        </Button>
      </div>
      <SettingsFieldGrid className="pt-2">
        <SettingsField id="ctem-ticketing-default" label={t_i18n("Default target")} {...help("default_target")}>
          <SearchableSelect
            id="ctem-ticketing-default"
            aria-labelledby={settingsFieldLabelId("ctem-ticketing-default")}
            aria-describedby={settingsFieldHintId("ctem-ticketing-default")}
            sort={false}
            pinned={[{ value: NONE, label: t_i18n("The first target") }]}
            options={targets.map((t) => ({ value: t.id, label: targetLabel(t) }))}
            value={toPicker(current.default_target)}
            onValueChange={(value) => setDraft({ ...current, default_target: fromPicker(value) })}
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
      <SettingsSaveBar dirty={dirty} saving={save.isPending} saveDisabled={!dirty} onSave={onSave} onCancel={() => { setDraft(null); setOpenSync(null); setChecked(false); }} />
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
