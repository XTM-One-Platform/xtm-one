// SPDX-License-Identifier: Apache-2.0

/**
 * The policy funnel of the loop trace v2 (#1979, Sam 24 Nov 2026: "the real funnel
 * on policy check ... right now it's too little"): one step per check of the
 * decision record's `policy_checks`, in the order the scope gate ran them
 * (backend/app/services/ctem/scoping/scope_gate.py), each with the rule in words, the
 * signal's value against the policy threshold and passed or failed, the steps
 * narrowing down to the gate's outcome and the one threshold with its source.
 *
 * A record with no check (no policy, or a signal stopped before the checks)
 * draws the outcome step alone.
 */
import { Icon } from "@filigran/design-system";
import type { CtemDecisionRecord, CtemSignalState } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatDayIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import {
  criticalityLevelLabel,
  decisionSentence,
  findingClassLabel,
  levelLabel,
  policyRuleLabel,
  SEVERITY_RULES,
  severityLevelLabel,
  signalStateLabel,
} from "./DecisionReason";
import { ExactSentence } from "./ExactSentence";
import { criticalityComparison } from "./criticality-rule-text";
import { thresholdSource, thresholdWithSource } from "./decision-primary-assets";
import { parkedAfterGate } from "./loop-stages";

type Translate = (id: string, values?: Record<string, string | number>) => string;
type PolicyCheck = NonNullable<CtemDecisionRecord["policy_checks"]>[number] & Record<string, unknown>;

/** #2631: a score the gate read nowhere; "not scored" is the note of a record written before it. */
const NO_SCORE_NOTES = new Set(["no score read", "not scored"]);

/** A check's level in words: a vulnerability severity or a criticality with its own keys (#4125 UX r1 B1), else a level. */
function checkLevel(check: PolicyCheck, value: unknown, t_i18n: Translate): string {
  const rule = String(check.rule);
  if (SEVERITY_RULES.has(rule)) return String(severityLevelLabel(value, t_i18n));
  return String(rule.includes("criticality") ? criticalityLevelLabel(value, t_i18n) : levelLabel(value, t_i18n));
}

/** A check's value in words: a level translated, a yes/no, a number as it is, an unscored score said so. */
function checkValue(check: PolicyCheck, t_i18n: Translate): string {
  if (NO_SCORE_NOTES.has(String(check.note ?? ""))) return t_i18n("No score read");
  const value = check.value;
  if (typeof value === "boolean") return value ? t_i18n("Yes") : t_i18n("No");
  if (typeof value === "number") return String(value);
  if (typeof value === "string" && value) return checkLevel(check, value, t_i18n);
  // An exclusion or an accepted risk carries its own fields, not a value.
  if (typeof check.kind === "string" && check.value === undefined) return String(check.kind);
  if (typeof check.owner === "string") return String(check.owner);
  return "";
}

/** "7.8 ≥ 7" or "5.3 < 7": the value against the threshold, when the check has both. */
function checkComparison(check: PolicyCheck, t_i18n: Translate): string {
  // #7389: both levels, each against its own minimum.
  const criticality = check.rule === "criticality" ? criticalityComparison(check, t_i18n) : null;
  if (criticality) return criticality;
  // #7563: nothing connected gives this score, so the other criteria decided.
  if (check.evaluated === false) return t_i18n("No connected source gives this score");
  const value = checkValue(check, t_i18n);
  // #4125: a dependency scope is not a level: "Development", never "Development < Runtime".
  if (check.rule === "dev_dependency") return value;
  // #4557 UX r1 B1: a finding class is not a level: "Note, not a weakness", never "note < weakness".
  // UX r2 B1: only a note is "not a weakness"; a passive, orphan, unlinked or unread finding is the class word alone.
  if (check.rule === "finding_class") {
    const found = findingClassLabel(check.value, t_i18n);
    return check.value === "note" && !check.passed ? t_i18n("{value}, not a weakness", { value: found }) : found;
  }
  const threshold = check.threshold;
  if (threshold === undefined || threshold === null || threshold === "") return value;
  // #7338: no CVSS anywhere: the source's severity was weighed against the band of the CVSS minimum.
  if (check.source === "severity") {
    return t_i18n("No CVSS read, severity {value}, minimum {threshold}", { value: severityLevelLabel(check.value, t_i18n), threshold: String(threshold) });
  }
  const minimum = checkLevel(check, threshold, t_i18n);
  if (!value || NO_SCORE_NOTES.has(String(check.note ?? ""))) return value ? t_i18n("{value}, minimum {threshold}", { value, threshold: minimum }) : minimum;
  return check.passed ? t_i18n("{value} ≥ {threshold}", { value, threshold: minimum }) : t_i18n("{value} < {threshold}", { value, threshold: minimum });
}

/** #4557 UX r2 B1: a finding OpenAEV could not be read is unknown: its class check did not run, never "Failed". */
function checkNotRun(check: PolicyCheck): boolean {
  return check.evaluated === false || (check.rule === "finding_class" && check.value === "unread");
}

/** #7563: where a score was read when it is not the signal's own: the module, the integration, or the public data. */
function checkSource(check: PolicyCheck, t_i18n: Translate, day: (iso: string) => string): string {
  const source = String(check.source ?? "");
  if (source === "public") {
    const at = String(check.read_at ?? "");
    return at ? t_i18n("Public data read on {date}", { date: day(at) }) : t_i18n("Public data");
  }
  return INTEGRATION_PROVIDER_NAMES[source] ?? "";
}

export function PolicyFunnel({ state, decision }: { state: CtemSignalState; decision: CtemDecisionRecord | null | undefined }) {
  const { t_i18n, intl } = useFormatter();
  const checks = (decision?.policy_checks ?? []) as PolicyCheck[];
  const scope = decision?.scope ?? null;
  const threshold = thresholdWithSource(scope?.threshold ? String(criticalityLevelLabel(scope.threshold, t_i18n)) : "", thresholdSource(decision), t_i18n);
  // #6328 UX round 2 B1: a signal parked at the case step after the gate passed reads the true gate result,
  // "In scope" with the passed icon; any other state reads the same label as its chip, never the raw state map.
  const parked = parkedAfterGate(state, decision);
  const stopped = !parked && decision?.outcome && decision.outcome !== "case";
  const gateResult = parked ? t_i18n("In scope") : t_i18n(signalStateLabel(state, decision));
  const sentence = (exact: boolean) => decisionSentence(decision, t_i18n, (iso) => formatDayIntl(intl, iso), { locale: intl.locale, exact });
  return (
    <ol className="flex min-w-0 flex-col gap-1" aria-label={t_i18n("Policy funnel")} data-testid="ctem-policy-funnel">
      {checks.map((check, index) => {
        // Each step narrows: the bar loses a little width at every check passed (a funnel, never a list).
        const inset = Math.min(index, 6) * 4;
        const notRun = checkNotRun(check);
        const source = checkSource(check, t_i18n, (iso) => formatDayIntl(intl, iso));
        return (
          <li
            key={`${index}-${check.rule}`}
            data-rule={check.rule}
            data-passed={notRun ? "not-run" : check.passed ? "true" : "false"}
            className={cn(
              "flex min-w-0 items-center gap-3 rounded-sm border px-3 py-2",
              check.passed || notRun ? "border-elevation-subtle layer-1 bg-elevation-default" : "border-feedback-error-primary layer-1 bg-elevation-hover",
            )}
            style={{ marginInline: `${inset}%` }}
          >
            <Icon
              name={notRun ? "minus" : check.passed ? "circle-check" : "circle-x"}
              size={16}
              className={cn(
                "shrink-0",
                notRun ? "text-default-secondary" : check.passed ? "text-feedback-success-primary" : "text-feedback-error-primary",
              )}
              aria-hidden
            />
            {/* Neither text is ever cut: the name keeps its width up to half of the row, the value wraps in the rest. */}
            <span className="max-w-1/2 shrink-0 content-compact font-medium">{policyRuleLabel(check.rule, t_i18n)}</span>
            <span className="min-w-0 flex-1 text-right content-compact tabular-nums" data-testid="ctem-policy-funnel-value">
              {checkComparison(check, t_i18n)}
              {source && <span className="block content-caption text-default-secondary">{source}</span>}
            </span>
            <span
              className={cn(
                "shrink-0 content-caption",
                notRun ? "text-default-secondary" : check.passed ? "text-feedback-success-primary" : "text-feedback-error-primary",
              )}
            >
              {notRun ? t_i18n("Not checked") : check.passed ? t_i18n("Passed") : t_i18n("Failed")}
            </span>
          </li>
        );
      })}
      <li
        data-rule="outcome"
        data-stopped={stopped ? "true" : "false"}
        className="flex min-w-0 items-center gap-3 rounded-sm border border-elevation-subtle layer-1 bg-elevation-hover px-3 py-2"
        style={{ marginInline: `${Math.min(checks.length, 6) * 4}%` }}
        data-testid="ctem-policy-funnel-outcome"
      >
        <Icon name={stopped ? "ban" : "shield-check"} size={16} className={cn("shrink-0", stopped ? "text-feedback-warning-primary" : "text-accent")} aria-hidden />
        <span className="min-w-0 flex-1">
          <span className="block content-compact font-medium">
            {t_i18n("Scope gate")}: {gateResult}
          </span>
          <span className="block content-caption text-default-secondary">
            <ExactSentence text={sentence(false)} exact={sentence(true)} />
            {threshold ? ` · ${t_i18n("Scope threshold")}: ${threshold}` : ""}
          </span>
        </span>
      </li>
    </ol>
  );
}
