// SPDX-License-Identifier: Apache-2.0

/**
 * How a CTEM case gets its owner (#4963): the four routing steps in order, each with where it is set and
 * the count of open cases it routed, and the default case owner (step 3) an administrator edits here: an
 * account or a platform group (a team). Saved through PATCH with `case_default_owner` alone (#1752); the
 * backend writes one audit entry and the next case sweep routes the open fallback cases again, never a case
 * a person assigned. Read from GET /ctem-cases/routing (administrators only).
 */
import { useState } from "react";
import { Icon, Spinner } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { SECTION_BAR_ANCHOR_CLASS } from "@/components/ui/section-index";
import { SettingsCard, SettingsSaveBar } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useUserDirectory } from "@/hooks/api/useAuthApi";
import { CTEM_CASE_ROUTING_BASES, useCtemCaseRouting, type CtemCaseRouting, type CtemCaseRoutingBasis } from "@/hooks/api/useCtemCasesApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useOrganizationContext, usePatchOrganizationContext } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";

/** The value of the "no default owner" choice: the decider takes the case. */
const NO_DEFAULT = "";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

const RoutingGlyph = ({ className }: { className?: string }) => <Icon name="users" size={16} className={className} aria-hidden />;

/** A default owner value as the read view shows it: a team, a person, or a value that names neither (UX r1 B1). */
export type ResolvedOwner = { kind: "team"; name: string; members: number } | { kind: "person"; name: string; email: string } | { kind: "unresolved"; value: string };

/** Resolve a stored default owner against the groups and the directory: a group by its name, a person by email. */
export function resolveOwner(
  value: string,
  groups: readonly { name: string; member_count?: number }[],
  people: readonly { email: string; full_name?: string | null }[],
): ResolvedOwner {
  const key = value.trim().toLowerCase();
  const group = groups.find((g) => g.name.toLowerCase() === key);
  if (group) return { kind: "team", name: group.name, members: group.member_count ?? 0 };
  const person = people.find((p) => p.email.toLowerCase() === key);
  if (person) return { kind: "person", name: person.full_name || person.email, email: person.email };
  return { kind: "unresolved", value: value.trim() };
}

/** The four routing steps (#4963), in the order the routing tries them. */
export const ROUTING_STEPS = CTEM_CASE_ROUTING_BASES.slice(0, 4) as readonly CtemCaseRoutingBasis[];

/** The name of a routing step. */
function stepLabel(step: CtemCaseRoutingBasis, t: Translate): string {
  switch (step) {
    case "asset_group":
      return t("Asset group owner");
    case "primary_asset":
      return t("Primary asset owner");
    case "default":
      return t("Default case owner");
    default:
      return t("CTEM decider");
  }
}

/** Where a routing step is set, in one line. */
function stepSource(step: CtemCaseRoutingBasis, routing: CtemCaseRouting, t: Translate, list: (names: string[]) => string): string {
  switch (step) {
    case "asset_group":
      return t("The owner of the asset group holding the most affected assets, set in CTEM > Inventory.");
    case "primary_asset":
      return t("The owner of the primary asset the case reaches, set in CTEM > Inventory.");
    case "default":
      return t("The account or team below, used when no asset group or primary asset has an owner.");
    default:
      return routing.decide_groups.length === 1
        ? t("The group {name}, as a team: the only group that decides with notifications on, set in Administration > Users and groups > Groups.", { name: routing.decide_groups[0] })
        : routing.decide_groups.length > 1
          ? t("The first member of the groups that decide with notifications on ({names}), set in Administration > Users and groups > Groups.", { names: list(routing.decide_groups) })
          : t("No group decides with notifications on: the first active administrator.");
  }
}

export function CaseRoutingCard({ id }: { id?: string }) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  // Read by every CTEM reader (#5131): CTEM > Cases > Configuration shows the routing read-only, Edit for administrators.
  const { data: routing, isError } = useCtemCaseRouting(true);
  const { data: context } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const [draft, setDraft] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const groupsRead = useGroups();
  const groups = groupsRead.data;
  const { data: people } = useUserDirectory(query);
  const stored = context?.profile.case_default_owner?.trim() ?? routing?.default_owner ?? "";
  // The read view names the saved person (UX r1 B1): the directory is asked for the stored email itself.
  const shown = stored || routing?.seed || "";
  const shownRead = useUserDirectory(shown.includes("@") ? shown : "");
  const shownPeople = shownRead.data;
  // A read still pending is never shown as "no match" (UX r2 B6): the placeholder of a previous email counts as pending.
  const ownerPending = groupsRead.isLoading || shownRead.isLoading || (shownRead.isPlaceholderData && shownRead.isFetching);


  const dirty = draft !== null && draft.trim() !== stored;
  const term = query.trim().toLowerCase();
  const groupOptions: SelectOption[] = (groups ?? [])
    .filter((g) => !term || g.name.toLowerCase().includes(term))
    .map((g) => ({ value: g.name, label: g.name, group: t_i18n("Teams"), description: t_i18n("{count, plural, =0 {no member} one {# member} other {# members}}", { count: g.member_count }) }));
  const peopleOptions: SelectOption[] = (people ?? []).map((p) => ({ value: p.email, label: p.full_name || p.email, description: p.email, group: t_i18n("People") }));
  const current = draft ?? stored;
  // The saved value keeps its name in the picker field (UX r2 B5): resolved like the read view, raw only when unresolved.
  const keptOwner = current ? resolveOwner(current, groups ?? [], [...(shownPeople ?? []), ...(people ?? [])]) : null;
  const kept: SelectOption[] =
    current && keptOwner && ![...groupOptions, ...peopleOptions].some((o) => o.value.toLowerCase() === current.toLowerCase())
      ? [
          keptOwner.kind === "team"
            ? { value: current, label: keptOwner.name, description: t_i18n("Team, {count, plural, =0 {no member} one {# member} other {# members}}", { count: keptOwner.members }) }
            : keptOwner.kind === "person"
              ? { value: current, label: keptOwner.name, description: keptOwner.email }
              : { value: current, label: current },
        ]
      : [];

  const onSave = () => {
    if (!context || draft === null) return;
    save.mutate(
      { fields: { case_default_owner: draft.trim() }, based_on_version: context.version ?? null },
      {
        onSuccess: () => {
          setDraft(null);
          setQuery("");
          toast({ title: t_i18n("Default case owner saved. Open cases routed by a fallback move at the next case sweep."), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("Default case owner was not saved"), description: err.message, variant: "error" }),
      },
    );
  };

  const ownerLines = (value: string) => {
    if (ownerPending) {
      return (
        <>
          <span className="block font-medium" data-testid="ctem-case-routing.default-owner-name">
            {value.trim()}
          </span>
          <span className="block" data-testid="ctem-case-routing.default-owner-pending">
            <Spinner size="sm" label={t_i18n("Loading")} />
          </span>
        </>
      );
    }
    const owner = resolveOwner(value, groups ?? [], shownPeople ?? []);
    const [name, secondary] =
      owner.kind === "team"
        ? [owner.name, t_i18n("Team, {count, plural, =0 {no member} one {# member} other {# members}}", { count: owner.members })]
        : owner.kind === "person"
          ? [owner.name, owner.email]
          : // A reader may not see every team or account: the saved value alone, never a claim that it names nobody.
            [owner.value, isAdmin ? t_i18n("No team or account has this name") : ""];
    return (
      <>
        <span className="block font-medium" data-testid="ctem-case-routing.default-owner-name">
          {name}
        </span>
        <span className="block text-default-secondary">{secondary}</span>
      </>
    );
  };

  const defaultLine = () => {
    if (stored) return ownerLines(stored);
    if (routing?.seed) {
      return (
        <>
          {ownerLines(routing.seed)}
          <span className="block text-default-secondary">{t_i18n("(from the deployment variable CTEM_CASE_DEFAULT_OWNER)")}</span>
        </>
      );
    }
    return <span className="text-default-secondary">{t_i18n("None: the CTEM decider takes the case")}</span>;
  };

  return (
    <SettingsCard
      id={id}
      className={SECTION_BAR_ANCHOR_CLASS}
      data-anchor="card"
      tabIndex={-1}
      data-testid="ctem-case-routing"
      icon={RoutingGlyph}
      title={t_i18n("Case owner routing")}
      description={t_i18n("A new CTEM case takes the owner of the first step that finds one, in this order. A case a person assigned keeps its owner.")}
      action={
        isAdmin && draft === null ? (
          <Button
            variant="secondary"
            className="gap-1.5"
            disabled={!context}
            aria-label={t_i18n("Edit {name}", { name: t_i18n("Default case owner") })}
            onClick={() => setDraft(stored)}
            data-testid="ctem-case-routing.edit"
          >
            <Icon name="pencil" size={16} aria-hidden /> {t_i18n("Edit")}
          </Button>
        ) : undefined
      }
    >
      {!routing ? (
        isError ? (
          <p className="text-default-secondary">{t_i18n("The case routing could not be read.")}</p>
        ) : (
          <Spinner size="sm" label={t_i18n("Loading")} />
        )
      ) : (
        <div className="space-y-4">
          <ol className="grid divide-y divide-[var(--border-elevation-subtle)] rounded-sm border border-elevation-subtle sm:grid-cols-[2rem_14rem_1fr_auto] sm:gap-x-2" data-testid="ctem-case-routing.steps">
            {ROUTING_STEPS.map((step, index) => {
              const labelId = `ctem-case-routing-${step}`;
              return (
                <li key={step} className="grid items-start gap-2 px-3 py-2 sm:col-span-4 sm:grid-cols-subgrid" data-testid={`ctem-case-routing.step-${step}`}>
                  <span className="text-default-secondary" aria-hidden>
                    {index + 1}.
                  </span>
                  <span id={labelId} className="font-medium">
                    {stepLabel(step, t_i18n)}
                  </span>
                  <span className="min-w-0 space-y-2">
                    <span className="block text-default-secondary">{stepSource(step, routing, t_i18n, (names) => intl.formatList(names, { type: "conjunction" }))}</span>
                    {step === "default" &&
                      (draft !== null ? (
                        <SearchableSelect
                          aria-labelledby={labelId}
                          className="w-full"
                          options={[...kept, ...groupOptions, ...peopleOptions]}
                          pinned={[{ value: NO_DEFAULT, label: t_i18n("None: the CTEM decider takes the case") }]}
                          onSearchChange={setQuery}
                          placeholder={t_i18n("Search a team or a person")}
                          value={draft}
                          onValueChange={setDraft}
                        />
                      ) : (
                        <span className="block" data-testid="ctem-case-routing.default-owner-value">
                          {defaultLine()}
                        </span>
                      ))}
                  </span>
                  <span className="whitespace-nowrap tabular-nums sm:text-right" data-testid={`ctem-case-routing.count-${step}`}>
                    {t_i18n("{count, plural, =0 {no open case} one {# open case} other {# open cases}}", { count: routing.counts[step] ?? 0 })}
                  </span>
                </li>
              );
            })}
          </ol>
          <p className="text-default-secondary" data-testid="ctem-case-routing.rest">
            {t_i18n(
              "{person, plural, =0 {No open case was assigned by a person.} one {# open case was assigned by a person.} other {# open cases were assigned by a person.}} {other, plural, =0 {Every other open case has a routed owner.} one {# open case has no routed owner.} other {# open cases have no routed owner.}}",
              { person: routing.counts.person ?? 0, other: routing.counts.other ?? 0 },
            )}
          </p>
          {draft !== null && <SettingsSaveBar dirty={dirty} saving={save.isPending} saveDisabled={!dirty} onSave={onSave} onCancel={() => { setDraft(null); setQuery(""); }} />}
        </div>
      )}
    </SettingsCard>
  );
}
