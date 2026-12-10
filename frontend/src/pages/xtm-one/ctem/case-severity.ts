// SPDX-License-Identifier: Apache-2.0

/**
 * The advisory severity of a case (#4362): the word a Dependabot advisory gives when no
 * member carries a numeric CVSS, shown "Severity: medium (advisory)" on the why line and
 * under the Max CVSS card instead of "Not scored".
 */
import type { CtemAdvisorySeverity } from "@/hooks/api/useCtemCasesApi";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** The sentence of each advisory severity. @i18n-keys */
const ADVISORY_SEVERITY_TEXT = {
  low: "Severity: low (advisory)",
  medium: "Severity: medium (advisory)",
  high: "Severity: high (advisory)",
  critical: "Severity: critical (advisory)",
} as const satisfies Record<CtemAdvisorySeverity, string>;

/** "Severity: medium (advisory)", in the reader's language. */
export function advisorySeverityText(severity: CtemAdvisorySeverity, t_i18n: Translate): string {
  return t_i18n(ADVISORY_SEVERITY_TEXT[severity]);
}
