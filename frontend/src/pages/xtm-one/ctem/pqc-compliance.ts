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

/**
 * The short name of each requirement of the catalog (ctem_pqc_compliance.REQUIREMENTS), by its key:
 * what a `deadline_risk` case event names, never its raw key. @i18n-keys
 */
export const PQC_REQUIREMENT_LABELS = {
  "nist-sp-800-52r2-tls": "NIST SP 800-52 Rev. 2: TLS 1.2 minimum",
  "chrome-ecdsa-p256-ca": "Chrome: no ECDSA P-256 certificate authority",
  "nist-ir-8547-deprecated": "NIST IR 8547: quantum-vulnerable algorithms deprecated",
  "cnsa-2-0-web-cloud": "CNSA 2.0: quantum-resistant key exchange",
  "nist-ir-8547-disallowed": "NIST IR 8547: quantum-vulnerable algorithms disallowed",
} as const;

/** The deadline of each requirement, as the server's catalog dates it (ISO day): read when the stored reason does not carry it. */
export const PQC_REQUIREMENT_DEADLINES: Readonly<Record<keyof typeof PQC_REQUIREMENT_LABELS, string>> = {
  "nist-sp-800-52r2-tls": "2024-01-01",
  "chrome-ecdsa-p256-ca": "2027-03-15",
  "nist-ir-8547-deprecated": "2030-12-31",
  "cnsa-2-0-web-cloud": "2033-12-31",
  "nist-ir-8547-disallowed": "2035-12-31",
};

/** What a `deadline_risk` case event stores, read back: the requirement, its status, its deadline and the endpoints that owe it. */
export interface PqcDeadlineRisk {
  requirement: keyof typeof PQC_REQUIREMENT_LABELS;
  status: "at_risk" | "overdue";
  deadline: string;
  /** Null when the stored reason does not say it. */
  endpoints: number | null;
}

/**
 * The risk a `deadline_risk` event carries (#3975): `to` is `<requirement key>:<status>`
 * (ctem_pqc_compliance.risk_marker), the reason ends with `<N> endpoint(s) still owe it`
 * (risk_reason). Null for another kind, an unknown requirement or status.
 */
export function pqcDeadlineRiskOf(event: { kind: string | null; to?: string | null; reason?: string | null }): PqcDeadlineRisk | null {
  if (event.kind !== "deadline_risk" || !event.to) return null;
  const cut = event.to.lastIndexOf(":");
  const key = event.to.slice(0, cut);
  const status = event.to.slice(cut + 1);
  if (cut < 1 || !Object.prototype.hasOwnProperty.call(PQC_REQUIREMENT_LABELS, key)) return null;
  if (status !== "at_risk" && status !== "overdue") return null;
  const requirement = key as keyof typeof PQC_REQUIREMENT_LABELS;
  const reason = event.reason ?? "";
  const count = /(\d+) endpoint\(s\) still owe it/.exec(reason);
  const deadline = /deadline (\d{4}-\d{2}-\d{2})/.exec(reason)?.[1] ?? PQC_REQUIREMENT_DEADLINES[requirement];
  return { requirement, status, deadline, endpoints: count ? Number(count[1]) : null };
}

/**
 * The event label of a deadline risk, by its status (UX round 5 on #3981, B1): a past deadline
 * is overdue, never "at risk". The History action, the event dialog and a gate's Next step lead
 * with it. @i18n-keys
 */
export const PQC_DEADLINE_RISK_LABELS = {
  at_risk: "Compliance deadline at risk",
  overdue: "Compliance deadline overdue",
} as const satisfies Record<PqcDeadlineRisk["status"], string>;

/** The deadline and the endpoints that owe it, in the user's locale: the second line of a History row (UX round 5 on #3981, B2). */
export function pqcDeadlineRiskFacts(risk: PqcDeadlineRisk, t_i18n: Translate, formatDay: (iso: string) => string): string {
  const deadline = formatDay(risk.deadline);
  if (risk.endpoints === null) return deadline;
  return t_i18n("{deadline}, {count, plural, one {# endpoint} other {# endpoints}}", { deadline, count: risk.endpoints });
}

/**
 * A deadline risk in words after its status label: the requirement, the deadline in the user's
 * locale, the endpoints that owe it (UX round 5 on #3981, B2: no repeated status, short enough
 * to read). The status is the label's (PQC_DEADLINE_RISK_LABELS).
 */
export function pqcDeadlineRiskText(risk: PqcDeadlineRisk, t_i18n: Translate, formatDay: (iso: string) => string): string {
  return t_i18n("{requirement}, {facts}", {
    requirement: t_i18n(PQC_REQUIREMENT_LABELS[risk.requirement]),
    facts: pqcDeadlineRiskFacts(risk, t_i18n, formatDay),
  });
}

/** The line under a deadline: the days left, due today, or the days past it. */
export function pqcDeadlineLine(daysLeft: number, t_i18n: Translate): string {
  if (daysLeft < 0) {
    return t_i18n("{count, plural, one {# day past the deadline} other {# days past the deadline}}", { count: -daysLeft });
  }
  return t_i18n("{count, plural, =0 {Due today} one {# day left} other {# days left}}", { count: daysLeft });
}
