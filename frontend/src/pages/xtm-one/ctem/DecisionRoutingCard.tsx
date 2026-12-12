// SPDX-License-Identifier: Apache-2.0

/**
 * Decision routing of CTEM > Cases > Configuration > Response (#5151): every decision card of a case goes to the case
 * owner. A group owner sends it to every member, the first answer decides. An owner who cannot decide hands it to the
 * members of the owning group who decide, else to the Decision fallback set here (a person or a group that decides),
 * else to the CTEM Operators; the case is then flagged "owner can't decide". An administrator's pin of the case owner
 * survives every re-route; an owner change moves the pending cards, damped so a card never bounces.
 *
 * The fallback is saved through PATCH with `case_decision_fallback` alone (#1752): `user:<id>` or `group:<id>`.
 * The picker offers only the groups that decide (a role with `ctem.cases.decide`, #5157); the people search names any account, the
 * backend skips a fallback that lost decide.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { SECTION_BAR_ANCHOR_CLASS } from "@/components/ui/section-index";
import { SettingsCard, SettingsField, SettingsSaveBar, settingsFieldLabelId } from "@/components/ui/settings-form";
import { SettingsReadField, SettingsReadGrid } from "@/components/ui/settings-read-view";
import { useToast } from "@/components/ui/toast";
import { useUserDirectory, useUserDirectoryByIds } from "@/hooks/api/useAuthApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useOrganizationContext, usePatchOrganizationContext } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";

import { RoutingSteps } from "./RoutingSteps";

/** The value of the "no fallback" choice: the CTEM Operators take the decision. */
const NO_FALLBACK = "";

const DecisionGlyph = ({ className }: { className?: string }) => <Icon name="workflow" size={16} className={className} aria-hidden />;

/** A stored fallback (`user:<id>`, `group:<id>`) split; null for an empty or malformed value. */
export function parseFallback(value: string | null | undefined): { kind: "user" | "group"; id: string } | null {
  const match = /^(user|group):([0-9a-f-]{36})$/i.exec((value ?? "").trim());
  return match ? { kind: match[1].toLowerCase() as "user" | "group", id: match[2].toLowerCase() } : null;
}

/** The routing chain, in order: each step's name and its one-line source (English, translated at render). @i18n-keys */
export const DECISION_ROUTING_STEPS = [
  { name: "Case owner", source: "The case owner. A group owner: every member gets the card, the first answer decides." },
  { name: "Owning team deciders", source: "An owner who cannot decide: the members of the owning group who decide." },
  { name: "Decision fallback", source: "Else the decision fallback below." },
  { name: "CTEM Operators", source: "Else the CTEM Operators." },
] as const;

/** The info bubble of the Decision fallback field: what it is, an example, who reads it, what an empty value does. @i18n-keys */
export const DECISION_FALLBACK_INFO = [
  "The person or team that decides a case card when its owner cannot decide and no member of the owning team can.",
  "Example: a security leads team that decides.",
  "Read by the decision routing of every case card.",
  "Empty: the CTEM Operators decide.",
] as const;

export function DecisionRoutingCard({ id }: { id?: string }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const { data: context } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const [draft, setDraft] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  // The groups list is an administrators route: a reader gets the saved value's name from the directory alone.
  const { data: groups } = useGroups();
  const { data: people } = useUserDirectory(isAdmin ? query : "");
  const stored = context?.profile.case_decision_fallback?.trim() ?? "";
  const parsed = parseFallback(stored);
  const { data: storedPeople } = useUserDirectoryByIds(parsed?.kind === "user" ? [parsed.id] : null);

  const deciders = (groups ?? []).filter((g) => g.ctem_decides);
  const term = query.trim().toLowerCase();
  const groupOptions: SelectOption[] = deciders
    .filter((g) => !term || g.name.toLowerCase().includes(term))
    .map((g) => ({ value: `group:${g.id}`, label: g.name, group: t_i18n("Teams"), description: t_i18n("{count, plural, =0 {no member} one {# member} other {# members}}", { count: g.member_count ?? 0 }) }));
  const peopleOptions: SelectOption[] = (people ?? []).map((p) => ({ value: `user:${p.id}`, label: p.full_name || p.email, description: p.email, group: t_i18n("People") }));

  const storedName = (() => {
    if (!parsed) return "";
    if (parsed.kind === "group") return (groups ?? []).find((g) => g.id === parsed.id)?.name ?? t_i18n("A team you cannot see");
    const person = (storedPeople ?? []).find((p) => p.id === parsed.id);
    return person ? person.full_name || person.email : t_i18n("A person you cannot see");
  })();
  const current = draft ?? stored;
  const kept: SelectOption[] = current && ![...groupOptions, ...peopleOptions].some((o) => o.value === current) && current === stored ? [{ value: current, label: storedName }] : [];
  const dirty = draft !== null && draft !== stored;
  const info = (
    <>
      {DECISION_FALLBACK_INFO.map((line) => (
        <p key={line}>{t_i18n(line)}</p>
      ))}
    </>
  );

  const onSave = () => {
    if (!context || draft === null) return;
    save.mutate(
      { fields: { case_decision_fallback: draft }, based_on_version: context.version ?? null },
      {
        onSuccess: () => {
          setDraft(null);
          setQuery("");
          toast({ title: t_i18n("Decision fallback saved. The next decision card follows it."), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("Decision fallback was not saved"), description: err.message, variant: "error" }),
      },
    );
  };

  return (
    <SettingsCard
      id={id}
      className={SECTION_BAR_ANCHOR_CLASS}
      data-anchor="card"
      tabIndex={-1}
      data-testid="ctem-decision-routing"
      icon={DecisionGlyph}
      title={t_i18n("Decision routing")}
      description={t_i18n("Every decision card of a case goes to its owner. A case owner an administrator set stays when the routing runs again.")}
      action={
        isAdmin && draft === null ? (
          <Button
            variant="secondary"
            className="gap-1.5"
            disabled={!context}
            aria-label={t_i18n("Edit {name}", { name: t_i18n("Decision fallback") })}
            onClick={() => setDraft(stored)}
            data-testid="ctem-decision-routing.edit"
          >
            <Icon name="pencil" size={16} aria-hidden /> {t_i18n("Edit")}
          </Button>
        ) : undefined
      }
    >
      <div className="space-y-4">
        <RoutingSteps
          testId="ctem-decision-routing"
          steps={DECISION_ROUTING_STEPS.map((step, index) => ({
            key: String(index + 1),
            name: t_i18n(step.name),
            source: <span className="block text-default-secondary">{t_i18n(step.source)}</span>,
          }))}
        />
        {draft === null ? (
          <SettingsReadGrid data-testid="ctem-decision-routing.read">
            <SettingsReadField
              label={t_i18n("Decision fallback")}
              info={info}
              value={parsed ? storedName : t_i18n("None: the CTEM Operators decide")}
            />
          </SettingsReadGrid>
        ) : (
          <SettingsField
            id="ctem-decision-routing-fallback"
            label={t_i18n("Decision fallback")}
            info={info}
            helper={t_i18n("Only teams that decide are listed. A person or team that loses the right to decide is skipped.")}
          >
            <SearchableSelect
              id="ctem-decision-routing-fallback"
              aria-labelledby={settingsFieldLabelId("ctem-decision-routing-fallback")}
              className="w-full"
              options={[...kept, ...groupOptions, ...peopleOptions]}
              pinned={[{ value: NO_FALLBACK, label: t_i18n("None: the CTEM Operators decide") }]}
              onSearchChange={setQuery}
              placeholder={t_i18n("Search a team that decides or a person")}
              value={draft}
              onValueChange={setDraft}
            />
          </SettingsField>
        )}
        {draft !== null && <SettingsSaveBar dirty={dirty} saving={save.isPending} saveDisabled={!dirty} onSave={onSave} onCancel={() => { setDraft(null); setQuery(""); }} />}
      </div>
    </SettingsCard>
  );
}
