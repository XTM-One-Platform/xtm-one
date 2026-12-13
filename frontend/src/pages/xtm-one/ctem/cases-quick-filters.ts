// SPDX-License-Identifier: Apache-2.0

/**
 * The quick filters of the CTEM Cases list (#1503): one full list, no state tabs.
 * A scope says which statuses the list holds (`?state=`: open by default, closed,
 * all, or one status a link names); toggles narrow it further and combine
 * (`?c_quick=mine,overdue`). Pure: the page draws the chips and translates the labels.
 */
import { CTEM_CASE_STATES, isOpenCaseState, type CtemCaseState, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import type { DataTableSort } from "@/lib/data-table-state";
import { caseDueFlags } from "./cases-due";

/** The scopes a chip sets; a link may also name one status (`?state=remediating`). */
export const CASE_SCOPES = ["open", "waiting_decision", "closed", "all"] as const;
export type CaseScopeChip = (typeof CASE_SCOPES)[number];
/**
 * A scope a link names that no chip draws (#4492): `in_work`, the open cases not waiting for a
 * decision, the "In work" figure of the home exposure funnel (`caseBranch` in exposure-funnel.ts).
 */
const CASE_LINK_SCOPES = ["in_work"] as const;
type CaseLinkScope = (typeof CASE_LINK_SCOPES)[number];
export type CaseScope = CaseScopeChip | CaseLinkScope | CtemCaseState;

/** The toggles, combinable with the scope and with each other. */
export const CASE_TOGGLES = ["mine", "unassigned", "overdue", "critical_high"] as const;
export type CaseToggle = (typeof CASE_TOGGLES)[number];

/** The page's DataTable key prefix (`urlKey`): saved views keep every `c_` key. */
export const CASES_TABLE_URL_KEY = "c_";

/**
 * The list's default sort (#4192): Last change (`updated_at ?? state_since`), newest first, so the
 * cases that just moved lead. Priority stays one click away. The table writes no `c_sort` while the
 * sort equals this default, so a saved view or a link made under the former Priority default
 * carries no sort and opens on this one; an explicit choice in the URL is kept.
 */
export const CASES_DEFAULT_SORT = { key: "last_change", direction: "desc" } as const satisfies DataTableSort;

/**
 * The URL key of the toggles (#3319). Under the table's prefix so a saved view keeps it, but
 * never one of the keys the table owns (`c_q` search, `c_sort`, `c_page`, `c_size`, `c_f_*`):
 * the toggles once lived in `c_q` and became the table's free-text search, which matched no case.
 */
export const CASE_TOGGLES_PARAM = `${CASES_TABLE_URL_KEY}quick`;

/** The table's search key, where links made before #3319 carry the toggles. */
const LEGACY_TOGGLES_PARAM = `${CASES_TABLE_URL_KEY}q`;

/**
 * English labels, translated where drawn. @i18n-keys
 * The open and closed scopes have their own keys: the bare "Open" is the verb
 * buttons use ("Ouvrir") and a scope names the cases it holds, plural adjective
 * ("Ouverts", "Fermés"). The waiting scope has its own key too: the status
 * label stays "En attente de décision" where a case shows it, and the chip reads
 * "En attente" so the toolbar keeps one row at 1080 px in every locale.
 */
export const CASE_QUICK_FILTER_LABEL = {
  open: "Open (case scope)",
  waiting_decision: "Waiting (case scope)",
  closed: "Closed (case scope)",
  all: "All",
  mine: "Mine",
  unassigned: "Unassigned",
  overdue: "Overdue",
  critical_high: "Critical and high",
} as const satisfies Record<CaseScopeChip | CaseToggle, string>;

/** The first-model states a saved link may still carry, read as the open scope. */
const LEGACY_SCOPES: ReadonlySet<string> = new Set(["needs_attention", "in_progress"]);

/** The `?state=` value read back: open when absent, unknown or a first-model state. */
export function readCaseScope(param: string | null): CaseScope {
  if (!param || LEGACY_SCOPES.has(param)) return "open";
  if ((CASE_SCOPES as readonly string[]).includes(param)) return param as CaseScopeChip;
  if ((CASE_LINK_SCOPES as readonly string[]).includes(param)) return param as CaseLinkScope;
  if ((CTEM_CASE_STATES as readonly string[]).includes(param)) return param as CtemCaseState;
  return "open";
}

/** The `?c_quick=` toggles read back, unknown values dropped, in their chip order. */
export function readCaseToggles(param: string | null): CaseToggle[] {
  const asked = new Set((param ?? "").split(",").map((s) => s.trim()));
  return CASE_TOGGLES.filter((t) => asked.has(t));
}

/** The `?c_quick=` value of a toggle set; empty when none. */
export function writeCaseToggles(toggles: readonly CaseToggle[]): string {
  return CASE_TOGGLES.filter((t) => toggles.includes(t)).join(",");
}

/**
 * A link or saved view made before #3319 carries the toggles in the table's search (`?c_q=critical_high`).
 * When `c_q` holds only toggle ids, the params with them moved to `c_quick` (merged with any there) and
 * the search dropped; else null (a real search, or nothing to move).
 */
export function migrateLegacyCaseToggles(params: URLSearchParams): URLSearchParams | null {
  const legacy = params.get(LEGACY_TOGGLES_PARAM);
  if (!legacy) return null;
  const parts = legacy.split(",").map((s) => s.trim()).filter(Boolean);
  if (parts.length === 0 || !parts.every((p) => (CASE_TOGGLES as readonly string[]).includes(p))) return null;
  const next = new URLSearchParams(params);
  next.delete(LEGACY_TOGGLES_PARAM);
  const merged = writeCaseToggles([...readCaseToggles(params.get(CASE_TOGGLES_PARAM)), ...readCaseToggles(legacy)]);
  next.set(CASE_TOGGLES_PARAM, merged);
  return next;
}

/** True when the case is in the scope. */
function inCaseScope(scope: CaseScope, c: Pick<CtemCaseSummary, "state">): boolean {
  if (scope === "all") return true;
  if (scope === "open") return isOpenCaseState(c.state);
  if (scope === "in_work") return isOpenCaseState(c.state) && c.state !== "waiting_decision";
  if (scope === "closed") return c.state === "resolved" || c.state === "accepted_risk";
  return c.state === scope;
}

type ToggleCase = Pick<CtemCaseSummary, "state" | "owner_user_id" | "owner_group_id" | "due_at" | "accepted_until" | "priority" | "sla_breached_at" | "sla_provisional">;

/** True when an open case waits on nobody: the sweep found no gate and no reminder, and nothing moved it since (#1736). */
export function isStalledCase(c: Pick<CtemCaseSummary, "state" | "stalled_since">): boolean {
  return Boolean(c.stalled_since) && isOpenCaseState(c.state);
}

/**
 * Whom an open case waits on, the "Waits on" facet of the list (#1736): a person (a gate), time (an armed
 * loop reminder, #4309), nobody (stalled), else none. A case with a gate and a reminder is in both; an armed
 * reminder is never "nobody".
 */
export function caseWaitFacet(
  c: Pick<CtemCaseSummary, "state" | "stalled_since" | "waiting_on" | "next_check">,
): ("person" | "time" | "nobody")[] {
  const facets: ("person" | "time" | "nobody")[] = [];
  if (c.state === "waiting_decision" && c.waiting_on) facets.push("person");
  if (c.next_check?.due_at && isOpenCaseState(c.state)) facets.push("time");
  if (facets.length === 0 && isStalledCase(c)) facets.push("nobody");
  return facets;
}

/**
 * True when the case passes the toggle; `me` is the caller's user id, `myTeams` the groups they
 * manage or belong to: a case one of them owns is theirs too ("Mine", #5271).
 */
function passesCaseToggle(toggle: CaseToggle, c: ToggleCase, now: number, me: string | null, myTeams: readonly string[]): boolean {
  if (toggle === "mine") return (me !== null && c.owner_user_id === me) || (!!c.owner_group_id && myTeams.includes(c.owner_group_id));
  if (toggle === "unassigned") return !c.owner_user_id && !c.owner_group_id;
  // An unproven case's SLA is indicative (#4312): a breach recorded before the verdict never counts.
  if (toggle === "overdue") return Boolean(c.sla_breached_at && !c.sla_provisional && isOpenCaseState(c.state)) || caseDueFlags(c, now).includes("overdue");
  return c.priority === "critical" || c.priority === "high";
}

/** The cases a scope and a toggle set keep. */
export function applyCaseQuickFilters<T extends ToggleCase>(
  cases: readonly T[],
  scope: CaseScope,
  toggles: readonly CaseToggle[],
  now: number,
  me: string | null,
  myTeams: readonly string[] = [],
): T[] {
  return cases.filter((c) => inCaseScope(scope, c) && toggles.every((t) => passesCaseToggle(t, c, now, me, myTeams)));
}

/**
 * The count a chip shows: a scope chip counts its scope under the active toggles,
 * a toggle chip counts what the list would hold with it added. So each count is
 * what one click on the chip shows. A demo copy (#3475) is in no count, even when the
 * hidden route `?c_demo=1` lists it (UX round 1 B2 on #3477, #3549).
 */
export function caseQuickFilterCount<T extends ToggleCase & { demo?: boolean }>(
  chip: CaseScopeChip | CaseToggle,
  all: readonly T[],
  scope: CaseScope,
  toggles: readonly CaseToggle[],
  now: number,
  me: string | null,
  myTeams: readonly string[] = [],
): number {
  const cases = all.filter((c) => !c.demo);
  if ((CASE_SCOPES as readonly string[]).includes(chip)) {
    return applyCaseQuickFilters(cases, chip as CaseScopeChip, toggles, now, me, myTeams).length;
  }
  const toggle = chip as CaseToggle;
  const next = toggles.includes(toggle) ? toggles : [...toggles, toggle];
  return applyCaseQuickFilters(cases, scope, next, now, me, myTeams).length;
}
