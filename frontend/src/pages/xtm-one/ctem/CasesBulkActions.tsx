// SPDX-License-Identifier: Apache-2.0

/**
 * The bulk actions of the Cases list (dev-docs/ctem-cases.md section 7.2, S5c of
 * #11545): Assign owner, Set due date, Accept risk, Merge, then Start as the
 * filled primary. Each goes through POST /ctem-cases/bulk (or /merge), so every
 * case keeps the rules of a single change: accepted risk needs an owner, a
 * reason and an expiry; a refused case is named with its rule, never dropped.
 *
 * `only` draws one of the actions alone ("assign" or "due") for one case, with the
 * same label and the same dialog: the next action of the "Act on this first" band
 * (#1176, UX round 1 on #1182, B3).
 *
 * The dialogs and their writes live in `useCaseActionDialogs`, which the case
 * page's More actions menu uses too (#1751): one dialog and one endpoint per
 * action, whichever surface opens it. The action list itself is
 * `case-actions.ts`.
 *
 * A person without the CTEM decide right (a CTEM viewer) gets none of them (#5130).
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Icon, Textarea } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { TOOLBAR_CONTROL_HEIGHT } from "@/components/ui/data-table";
import { DateFilterInput } from "@/components/ui/date-filter-input";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useMe, useUserDirectory } from "@/hooks/api/useAuthApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import {
  useBulkUpdateCtemCases,
  useMergeCtemCases,
  type CtemCaseBulkResult,
  type CtemCaseSummary,
  type CtemCaseUpdate,
  type CtemMergeNotCovered,
} from "@/hooks/api/useCtemCasesApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useFormatter } from "@/i18n";
import { ACCEPTED_RISKS_PATH } from "@/lib/organization-profile-tabs";
import type { Group, UserDirectoryItem } from "@/types";
import { acceptanceMaxDay } from "./case-acceptance";
import { BULK_CASE_ACTIONS, caseActionDef, type CaseActionId } from "./case-actions";

type CaseActionDialog = "assign" | "due" | "accept" | "merge";
type BulkDialog = CaseActionDialog | null;

const REASON_MAX = 500;

/** The first of *list*, then how many more: "a, b, c, +2". */
const firstOf = (list: string[]) => [...list.slice(0, 3), ...(list.length > 3 ? [`+${list.length - 3}`] : [])].join(", ");

/** What a merge left out of an accepted risk, each with its devices: "CVE-2026-1002 (srv-a), CVE-2026-1003" (#6726). */
const notCoveredNames = (left: CtemMergeNotCovered[]) =>
  firstOf(left.map((i) => (i.devices.length ? `${i.name} (${firstOf(i.devices)})` : i.name)));

function inDays(days: number): string {
  return new Date(Date.now() + days * 86_400_000).toISOString().slice(0, 10);
}

/** The owner a case action gives (#5246): a person, or a team (a platform group) led by its first active manager. */
export type CaseOwnerChoice = { kind: "person"; person: UserDirectoryItem } | { kind: "team"; team: Group };

/** The case update fields of an owner choice: a person id, or a team id (exclusive, #5246). */
export function ownerFields(choice: CaseOwnerChoice): Pick<CtemCaseUpdate, "owner_user_id" | "owner_group_id"> {
  return choice.kind === "team" ? { owner_group_id: choice.team.id } : { owner_user_id: choice.person.id };
}

/** The teams whose name holds *query* (case-insensitive), by name; none under two letters (pure, #5246). */
export function matchingTeams(groups: readonly Group[], query: string): Group[] {
  const q = query.trim().toLocaleLowerCase();
  if (q.length < 2) return [];
  return groups.filter((g) => g.name.toLocaleLowerCase().includes(q)).sort((a, b) => a.name.localeCompare(b.name));
}

const GROUP_LABEL_CLASS = "px-3 pt-2 pb-1 content-compact font-medium text-default-secondary";

const OPTION_CLASS =
  "flex w-full min-w-0 items-center gap-2 px-3 py-2 text-left content-base hover:bg-elevation-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus";

/**
 * A search over people (the non-admin directory) and teams (the platform groups) together (#5246):
 * type two letters, pick one. Each result says what it is, with its icon and its secondary line.
 * Teams come first, then people, each under its labelled group (UX r1 B1 on #5250: the few
 * teams stay visible above a long people list); every cut name carries its tooltip (B2). A list that
 * cannot be read says so here, with a retry: the form around the picker stays (#7337).
 */
export function OwnerPicker({ id, value, onChange }: { id: string; value: CaseOwnerChoice | null; onChange: (c: CaseOwnerChoice | null) => void }) {
  const { t_i18n } = useFormatter();
  const [query, setQuery] = useState("");
  const directory = useUserDirectory(query, { throwOnError: false });
  const platformGroups = useGroups({ throwOnError: false });
  const people = directory.data;
  const groups = platformGroups.data;
  const failed = [directory, platformGroups].filter((read) => read.isError);
  if (value) {
    const label = value.kind === "team" ? value.team.name : value.person.full_name || value.person.email;
    return (
      <div className="flex items-center justify-between gap-2 content-base">
        <span className="flex min-w-0 items-center gap-2">
          <Icon name={value.kind === "team" ? "users" : "user"} size={16} className="shrink-0 text-default-secondary" aria-hidden />
          <TruncatedText text={label} className="min-w-0" />
          <span className="shrink-0 content-compact text-default-secondary">
            {value.kind === "team" ? t_i18n("Team") : t_i18n("Person (owner picker)")}
          </span>
        </span>
        <Button variant="ghost" size="sm" onClick={() => onChange(null)}>
          {t_i18n("Change")}
        </Button>
      </div>
    );
  }
  const persons = query.trim().length >= 2 ? (people ?? []) : [];
  const teams = matchingTeams(groups ?? [], query);
  return (
    <div className="space-y-1">
      <Input
        id={id}
        aria-labelledby={settingsFieldLabelId(id)}
        placeholder={t_i18n("Search a person or a team")}
        value={query}
        onChange={(e) => setQuery(e.target.value)}
      />
      {failed.length > 0 && (
        <p role="alert" className="content-compact text-feedback-error-primary">
          {t_i18n("The people and teams could not be read")}{" "}
          <button type="button" className="underline" onClick={() => failed.forEach((read) => void read.refetch())}>
            {t_i18n("Retry")}
          </button>
        </p>
      )}
      {query.trim().length >= 2 && (failed.length === 0 || persons.length + teams.length > 0) && (
        <div className="max-h-48 overflow-y-auto rounded-sm border border-elevation-subtle" role="listbox" aria-label={t_i18n("People and teams")}>
          {persons.length + teams.length === 0 ? (
            <div className="px-3 py-2 content-compact text-default-secondary">{t_i18n("No match")}</div>
          ) : (
            <>
              {teams.length > 0 && (
                <div role="group" aria-label={t_i18n("Teams (owner picker)")} data-testid="ctem-owner-group-teams">
                  <div className={GROUP_LABEL_CLASS} aria-hidden>
                    {t_i18n("Teams (owner picker)")}
                  </div>
                  {teams.map((g) => (
                    <div key={`team-${g.id}`} role="option" aria-selected={false} data-testid="ctem-owner-option-team">
                      <button type="button" className={OPTION_CLASS} onClick={() => onChange({ kind: "team", team: g })}>
                        <Icon name="users" size={16} className="shrink-0 text-default-secondary" aria-hidden />
                        <TruncatedText text={g.name} className="min-w-0" />
                        <span className="shrink-0 text-default-secondary">
                          {t_i18n("{count, plural, one {Team, # member} other {Team, # members}}", { count: g.member_count })}
                        </span>
                      </button>
                    </div>
                  ))}
                </div>
              )}
              {persons.length > 0 && (
                <div role="group" aria-label={t_i18n("People (owner picker)")} data-testid="ctem-owner-group-people">
                  <div className={GROUP_LABEL_CLASS} aria-hidden>
                    {t_i18n("People (owner picker)")}
                  </div>
                  {persons.map((p) => (
                    <div key={`person-${p.id}`} role="option" aria-selected={false} data-testid="ctem-owner-option-person">
                      <button type="button" className={OPTION_CLASS} onClick={() => onChange({ kind: "person", person: p })}>
                        <Icon name="user" size={16} className="shrink-0 text-default-secondary" aria-hidden />
                        <TruncatedText text={p.full_name || p.email} className="min-w-0" />
                        {p.full_name && p.full_name !== p.email && (
                          <TruncatedText text={p.email} className="min-w-0 text-default-secondary" />
                        )}
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * The dialogs of the case actions and their writes, for the cases given: the
 * bulk bar passes the selection, the case page its one case. `mergeTargets`
 * set means one case merged INTO another (the case page): the dialog picks
 * the case to merge into among them and `onMerged` gets its id, since the
 * merged case is gone. Unset, Merge keeps one of the selected cases.
 */
export function useCaseActionDialogs({
  cases,
  onDone,
  mergeTargets,
  mergeTargetsLoading = false,
  onMerged,
}: {
  cases: CtemCaseSummary[];
  onDone: () => void;
  mergeTargets?: CtemCaseSummary[];
  /** The case page reads its merge targets when the dialog opens (#1986): true while that read runs. */
  mergeTargetsLoading?: boolean;
  onMerged?: (targetId: string) => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const { data: me } = useMe();
  const bulk = useBulkUpdateCtemCases();
  const merge = useMergeCtemCases();
  const [dialog, setDialog] = useState<BulkDialog>(null);
  const [owner, setOwner] = useState<CaseOwnerChoice | null>(null);
  const [due, setDue] = useState(inDays(30));
  const [reason, setReason] = useState("");
  const [expiry, setExpiry] = useState(acceptanceMaxDay);
  const [target, setTarget] = useState("");
  const [formError, setFormError] = useState<string | null>(null);

  const count = cases.length;
  const open = (kind: BulkDialog) => {
    setOwner(null);
    setDue(inDays(30));
    setReason("");
    setExpiry(acceptanceMaxDay());
    setTarget(mergeTargets ? "" : (cases[0]?.id ?? ""));
    setFormError(null);
    setDialog(kind);
  };

  // A refusal of every case is written in the dialog when one is open; Start opens
  // none, so it gets the same lines as an error toast and keeps the selection.
  const report = (result: CtemCaseBulkResult, fromDialog = true) => {
    if (result.failed.length === 0) {
      toast({
        title: t_i18n("{count, plural, one {# case updated} other {# cases updated}}", { count: result.updated.length }),
        // An acceptance is found again in the ledger (#6744).
        action: fromDialog && dialog === "accept" ? { label: t_i18n("Open the accepted risks"), onClick: () => navigate(ACCEPTED_RISKS_PATH) } : undefined,
        variant: "success",
      });
      setDialog(null);
      onDone();
      return;
    }
    const title = (id: string) => cases.find((c) => c.id === id)?.title ?? id;
    const lines = result.failed.map((f) => `${title(f.id)}: ${f.reason}`).join("\n");
    const refused = t_i18n("{count, plural, one {# case refused} other {# cases refused}}", { count: result.failed.length });
    if (result.updated.length === 0) {
      if (fromDialog) setFormError(lines);
      else toast({ title: refused, description: lines, variant: "error" });
      return;
    }
    toast({ title: refused, description: lines, variant: "info" });
    setDialog(null);
    onDone();
  };

  const apply = (change: CtemCaseUpdate) =>
    bulk.mutate({ ...change, case_ids: cases.map((c) => c.id) }, { onSuccess: (result) => report(result), onError: (err) => setFormError(err.message) });

  // Start keeps an owner already set, a team or a person (#5271), and gives the caller the unowned ones (the case page rule).
  const start = () => {
    const isOwned = (c: (typeof cases)[number]) => Boolean(c.owner_user_id || c.owner_group_id);
    const unowned = cases.filter((c) => !isOwned(c)).map((c) => c.id);
    const owned = cases.filter(isOwned).map((c) => c.id);
    const runs: Promise<CtemCaseBulkResult>[] = [];
    if (unowned.length) runs.push(bulk.mutateAsync({ case_ids: unowned, state: "remediating", owner_user_id: me?.id }));
    if (owned.length) runs.push(bulk.mutateAsync({ case_ids: owned, state: "remediating" }));
    Promise.all(runs)
      .then((results) =>
        report({ updated: results.flatMap((r) => r.updated), failed: results.flatMap((r) => r.failed) }, false),
      )
      .catch((err: Error) => toast({ title: t_i18n("Start failed"), description: err.message, variant: "error" }));
  };

  const confirm = () => {
    if (dialog === "assign" && owner) apply(ownerFields(owner));
    else if (dialog === "due") apply({ due_at: `${due}T23:59:59Z` });
    else if (dialog === "accept" && owner)
      apply({ state: "accepted_risk", ...ownerFields(owner), reason: reason.trim(), accepted_until: `${expiry}T23:59:59Z` });
    else if (dialog === "merge" && target)
      merge.mutate(
        { target_id: target, case_ids: cases.filter((c) => c.id !== target).map((c) => c.id) },
        {
          onSuccess: (survivor) => {
            const merged = mergeTargets ? count : count - 1;
            const title = t_i18n("{count, plural, one {# case merged} other {# cases merged}}", { count: merged });
            const left = survivor?.not_covered ?? [];
            if (left.length === 0) toast({ title, variant: "success" });
            else
              toast({
                title,
                description: t_i18n(
                  "{count, plural, one {# issue the accepted risk does not cover is decided on its own: {names}} other {# issues the accepted risk does not cover are decided on their own: {names}}}",
                  { count: left.length, names: notCoveredNames(left) },
                ),
                variant: "info",
                durationMs: 12_000,
              });
            setDialog(null);
            if (mergeTargets) onMerged?.(target);
            else onDone();
          },
          onError: (err) => setFormError(err.message),
        },
      );
  };

  const titles: Record<Exclude<BulkDialog, null>, string> = {
    assign: t_i18n("Assign CTEM owner"),
    due: t_i18n("Set due date"),
    accept: t_i18n("Accept risk"),
    merge: mergeTargets
      ? t_i18n("Merge into another case")
      : t_i18n("{count, plural, one {Merge # case} other {Merge # cases}}", { count }),
  };
  const pending = bulk.isPending || merge.isPending;
  const canConfirm =
    !pending &&
    ((dialog === "assign" && owner !== null) ||
      (dialog === "due" && Boolean(due)) ||
      (dialog === "accept" && owner !== null && Boolean(reason.trim()) && Boolean(expiry)) ||
      (dialog === "merge" && Boolean(target)));

  const dialogs = (
    <Dialog open={dialog !== null} onOpenChange={(o) => !o && setDialog(null)}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>{dialog ? titles[dialog] : ""}</DialogTitle>
          <DialogDescription>{t_i18n("{count, plural, one {Applies to # case} other {Applies to # cases}}", { count })}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {(dialog === "assign" || dialog === "accept") && (
            <SettingsField
              id="bulk-owner"
              label={t_i18n("CTEM owner")}
              helper={t_i18n("A team leads each case through its first active manager, else its first active member, who must see at least one issue of each case.")}
              required
            >
              <OwnerPicker id="bulk-owner" value={owner} onChange={setOwner} />
            </SettingsField>
          )}
          {dialog === "due" && (
            <SettingsField id="bulk-due" label={t_i18n("Due date")} required>
              <DateFilterInput id="bulk-due" aria-labelledby={settingsFieldLabelId("bulk-due")} min={inDays(0)} value={due} onChange={setDue} />
            </SettingsField>
          )}
          {dialog === "accept" && (
            <>
              <SettingsField id="bulk-reason" label={t_i18n("Reason")} required>
                <Textarea
                  id="bulk-reason"
                  aria-labelledby={settingsFieldLabelId("bulk-reason")}
                  rows={3}
                  maxLength={REASON_MAX}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                />
              </SettingsField>
              <SettingsField id="bulk-expiry" label={t_i18n("Expires on")} helper={t_i18n("The cases return to New on that day.")} required>
                <DateFilterInput
                  id="bulk-expiry"
                  aria-labelledby={settingsFieldLabelId("bulk-expiry")}
                  aria-describedby={settingsFieldHintId("bulk-expiry")}
                  min={inDays(1)}
                  max={acceptanceMaxDay()}
                  value={expiry}
                  onChange={setExpiry}
                />
              </SettingsField>
            </>
          )}
          {dialog === "merge" && mergeTargets && (
            <SettingsField
              id="bulk-target"
              label={t_i18n("Case to merge into")}
              helper={t_i18n("It keeps its state, owner and history, and takes the issues and history of this case.")}
              required
            >
              {mergeTargetsLoading ? (
                <p role="status" className="content-compact text-default-secondary">{t_i18n("Loading…")}</p>
              ) : mergeTargets.length === 0 ? (
                <p className="content-compact text-default-secondary">{t_i18n("No other open case to merge into")}</p>
              ) : (
                <SearchableSelect
                  id="bulk-target"
                  aria-labelledby={settingsFieldLabelId("bulk-target")}
                  placeholder={t_i18n("Search a case")}
                  options={mergeTargets.map((c) => ({ value: c.id, label: c.title, keywords: [c.product_label] }))}
                  value={target}
                  onValueChange={setTarget}
                  className="w-full"
                />
              )}
            </SettingsField>
          )}
          {dialog === "merge" && !mergeTargets && (
            <SettingsField
              id="bulk-target"
              label={t_i18n("Case to keep")}
              helper={
                cases.find((c) => c.id === target)?.state === "accepted_risk"
                  ? t_i18n("It stays an accepted risk and takes the history of the others. An issue the accepted risk does not cover is decided on its own.")
                  : t_i18n("It keeps its state, owner and history, and takes the issues and history of the others.")
              }
              required
            >
              <Select value={target} onValueChange={setTarget}>
                <SelectTrigger id="bulk-target" aria-labelledby={settingsFieldLabelId("bulk-target")}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {cases.map((c) => (
                    <SelectItem key={c.id} value={c.id}>
                      {c.title}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </SettingsField>
          )}
          {formError && (
            <p className="whitespace-pre-line content-compact text-feedback-error-primary" role="alert">
              {formError}
            </p>
          )}
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={() => setDialog(null)}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={confirm} disabled={!canConfirm}>
            {dialog ? titles[dialog] : ""}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );

  return { open, start, dialogs, pending };
}

/** The test handles of the bulk bar's buttons (the others have none). */
const BULK_BUTTON_TESTID: Partial<Record<CaseActionId, string>> = {
  assign: "ctem-cases-bulk-assign",
  merge: "ctem-cases-bulk-merge",
  start: "ctem-cases-bulk-start",
};

export function CasesBulkActions({
  cases,
  onDone,
  only,
}: {
  cases: CtemCaseSummary[];
  onDone: () => void;
  only?: "assign" | "due";
}) {
  const { t_i18n } = useFormatter();
  const { decide } = useCtemRights();
  const { open, start, dialogs, pending } = useCaseActionDialogs({ cases, onDone });
  const count = cases.length;

  // A CTEM viewer gets no case action anywhere this bar is drawn (#5130): the server refuses them.
  if (!decide) return null;

  return (
    <>
      {only === "assign" && (
        <Button size="sm" variant="ghost" className={TOOLBAR_CONTROL_HEIGHT} onClick={() => open("assign")} data-testid="ctem-cases-single-assign">
          {t_i18n("Assign CTEM owner")}
        </Button>
      )}
      {only === "due" && (
        <Button size="sm" variant="ghost" className={TOOLBAR_CONTROL_HEIGHT} onClick={() => open("due")} data-testid="ctem-cases-single-due">
          {t_i18n("Set due date")}
        </Button>
      )}
      {!only &&
        BULK_CASE_ACTIONS.map((id) =>
          id === "start" ? (
            <Button key={id} size="sm" className={TOOLBAR_CONTROL_HEIGHT} onClick={start} disabled={pending} data-testid={BULK_BUTTON_TESTID[id]}>
              {t_i18n(caseActionDef(id).label)}
            </Button>
          ) : (
            <Button
              key={id}
              size="sm"
              variant="ghost"
              className={TOOLBAR_CONTROL_HEIGHT}
              onClick={() => open(id as CaseActionDialog)}
              disabled={id === "merge" && count < 2}
              title={id === "merge" && count < 2 ? t_i18n("Select 2 cases or more to merge them") : undefined}
              data-testid={BULK_BUTTON_TESTID[id]}
            >
              {t_i18n(caseActionDef(id).label)}
            </Button>
          ),
        )}
      {dialogs}
    </>
  );
}
