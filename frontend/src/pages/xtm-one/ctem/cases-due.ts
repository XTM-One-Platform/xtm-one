// SPDX-License-Identifier: Apache-2.0

/**
 * The time flags of a CTEM case (dev-docs/ctem-cases.md section 7.4): overdue
 * (an open case past its {@link caseDeadline}) and expiring (an accepted risk whose
 * acceptance ends within {@link EXPIRING_DAYS} days). One definition for the
 * command center row and the Cases list filter it links to, so the figure
 * and the filtered list always agree.
 */
import { isOpenCaseState, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";

/** How far ahead an accepted risk counts as expiring. */
export const EXPIRING_DAYS = 14;

const DAY_MS = 24 * 3600 * 1000;

export type CaseDueFlag = "overdue" | "expiring";

type DatedCase = Pick<CtemCaseSummary, "due_at"> &
  Partial<Pick<CtemCaseSummary, "due_source" | "sla_due_at" | "sla_breached_at" | "sla_provisional">>;

/**
 * The date an open case is late after: the earlier of its running SLA and the due date someone chose (#6869).
 * A chosen date never hides an SLA that has passed; an unproven case's SLA is indicative (#4312) and never
 * counts. Mirror of the backend `ctem_case_due.deadline_of`; the date a page shows is always `due_at`.
 */
export function caseDeadline(c: DatedCase): string | null {
  const sla = c.sla_provisional ? null : (c.sla_due_at ?? c.sla_breached_at ?? null);
  const due = c.due_source === "sla" ? null : c.due_at;
  if (!sla || !due) return sla ?? due;
  return Date.parse(sla) <= Date.parse(due) ? sla : due;
}

/** The flags of one case at `now` (ms since the epoch). */
export function caseDueFlags(c: DatedCase & Pick<CtemCaseSummary, "state" | "accepted_until">, now: number): CaseDueFlag[] {
  const flags: CaseDueFlag[] = [];
  const deadline = caseDeadline(c);
  if (isOpenCaseState(c.state) && deadline && Date.parse(deadline) <= now) flags.push("overdue");
  if (c.state === "accepted_risk" && c.accepted_until) {
    const until = Date.parse(c.accepted_until);
    if (until >= now && until - now <= EXPIRING_DAYS * DAY_MS) flags.push("expiring");
  }
  return flags;
}

/**
 * The Cases list on one state, on all states with one due flag, or on the open
 * cases of one CTEM phase (`c_f_phase`, #1621; with `waiting`, those waiting for a decision).
 */
export function casesListHref(target: { state: string } | { due: CaseDueFlag } | { phase: string; waiting?: boolean }): string {
  if ("phase" in target) {
    return target.waiting ? `/ctem/cases?state=waiting_decision&c_f_phase=${target.phase}` : `/ctem/cases?c_f_phase=${target.phase}`;
  }
  return "state" in target ? `/ctem/cases?state=${target.state}` : `/ctem/cases?state=all&c_f_due=${target.due}`;
}
