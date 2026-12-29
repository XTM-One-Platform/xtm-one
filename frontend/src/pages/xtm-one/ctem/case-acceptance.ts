// SPDX-License-Identifier: Apache-2.0

/**
 * The default length of an accepted risk, in days: the backend's DEFAULT_MAX_ACCEPTANCE
 * (backend/app/services/ctem_cases.py). A default, not a limit (#6744): the backend takes any later day. The Accept
 * risk dialog of the case page also uses it as its latest day.
 */
export const ACCEPTANCE_MAX_DAYS = 90;

/** The UTC day `days` from now, `yyyy-mm-dd`. */
export function utcDayIn(days: number, now: number = Date.now()): string {
  return new Date(now + days * 86_400_000).toISOString().slice(0, 10);
}

/** The default expiry day of an acceptance, the end of that UTC day included (#2490). */
export function acceptanceMaxDay(now: number = Date.now()): string {
  return utcDayIn(ACCEPTANCE_MAX_DAYS, now);
}

/** A `yyyy-mm-dd` day as the end of that day in UTC: the expiry an acceptance sends (#2490). */
export function acceptanceEndOfDay(day: string): string {
  return `${day}T23:59:59Z`;
}

/** The `accepted_until` of an option that accepts the risk with no end date (ctem_gate_answer.NO_END_DATE). */
export const NO_END_DATE = "none";

/** Whether the end day an option carries is over: it lasts to the end of that UTC day. Pure. */
export function acceptanceDayPassed(until: string | null | undefined): boolean {
  return !!until && until !== NO_END_DATE && until < utcDayIn(0);
}

/** The option keys that accept the risk: the backend's `_ACCEPTS_RISK` (ctem_gate_answer.py, #5170). */
const ACCEPT_KEYS = new Set(["accept_risk", "accept", "accept_the_risk", "accepted_risk"]);
const ACCEPT_HEADS = ["accept the risk", "accept risk"];

/** Whether an option (its key, or its label) accepts the risk, as `ctem_gate_answer.accepts_risk` reads it. Pure. */
export function acceptsRisk(key: string | null | undefined, label?: string | null): boolean {
  return [key, label].some((value) => {
    const text = (value ?? "").trim().toLowerCase().replace(/[\s_-]+/g, " ").trim();
    return !!text && (ACCEPT_KEYS.has(text.replace(/ /g, "_")) || ACCEPT_HEADS.some((head) => text.startsWith(head)));
  });
}

/** Whether *correlationKey* names a CTEM remediation decision, whose accept option records the acceptance (#5174). */
export function isRemediationDecision(correlationKey: string | null | undefined): boolean {
  return (correlationKey ?? "").startsWith("ctem:remediation:");
}

/** The case a remediation decision is about, from its key; null when the key names none. */
export function remediationCaseId(correlationKey: string | null | undefined): string | null {
  return (correlationKey ?? "").match(/^ctem:remediation:([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/i)?.[1] ?? null;
}
