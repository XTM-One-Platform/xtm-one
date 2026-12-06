// SPDX-License-Identifier: Apache-2.0

/**
 * Pure helpers of the post-quantum compliance card (#3975): the status badge
 * of a requirement and the deadline line under its date. The view itself is
 * computed by the backend (services/ctem_pqc_compliance.py); nothing here
 * recomputes a status.
 */
import type { PqcComplianceRequirement, PqcComplianceStatus } from "@/hooks/api/useCtemCasesApi";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** The label of each status. @i18n-keys */
export const PQC_STATUS_LABELS = {
  overdue: "Overdue",
  at_risk: "At risk",
  migrating: "Migrating",
  ready: "Ready",
  no_data: "Not read yet",
} as const satisfies Record<PqcComplianceStatus, string>;

/** The statuses, the most urgent first: the server's own order (ctem_pqc_compliance.STATUSES). */
export const PQC_STATUS_ORDER: readonly PqcComplianceStatus[] = ["overdue", "at_risk", "migrating", "ready", "no_data"];

/** The badge variant of each status. */
export const PQC_STATUS_VARIANTS: Record<PqcComplianceStatus, "destructive" | "warning" | "outline" | "success"> = {
  overdue: "destructive",
  at_risk: "warning",
  migrating: "outline",
  ready: "success",
  no_data: "outline",
};

/** The readiness groups of a requirement whose case is still open, the row's link target first. */
export function pqcOpenCases(requirement: PqcComplianceRequirement): PqcComplianceRequirement["groups"] {
  return requirement.groups.filter((g) => g.open && g.case_id);
}

/** True when no requirement could be judged: no TLS endpoint was read yet. */
export function pqcNothingRead(requirements: PqcComplianceRequirement[]): boolean {
  return requirements.length > 0 && requirements.every((r) => r.status === "no_data");
}

/** The line under a deadline: the days left, due today, or the days past it. */
export function pqcDeadlineLine(daysLeft: number, t_i18n: Translate): string {
  if (daysLeft < 0) {
    return t_i18n("{count, plural, one {# day past the deadline} other {# days past the deadline}}", { count: -daysLeft });
  }
  return t_i18n("{count, plural, =0 {Due today} one {# day left} other {# days left}}", { count: daysLeft });
}
