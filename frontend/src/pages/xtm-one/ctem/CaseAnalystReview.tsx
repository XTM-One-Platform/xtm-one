// SPDX-License-Identifier: Apache-2.0

/**
 * "Analyst review" on a case page (CTEM-16-UI, #1115, gate `ctem.analyst_review`):
 * the threat package the fleet drafted in OpenCTI (a Grouping, its link), whether
 * it is still in its draft (never "coverage requested" while the coverage sits
 * in the draft, and a signal once the draft outlives the case SLA, #1480) or
 * validated with its security coverage requested, and the gate: "Analyst review skipped by
 * policy" when it ran without a person (never hidden), the waiting review on the
 * unified work-item decision card (dev-docs/human-gates.md), never a CTEM card,
 * or who answered: a person or the analyst's mark in OpenCTI. A viewer who does
 * not read OpenCTI sees that a package exists, not which. Left out of the page
 * while there is no package and no review gate event or record (#2786), unless
 * OpenCTI is not connected: then it says so, with Connect.
 */
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { TruncatedText } from "@/components/ui/truncated-text";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { holdsAnswer } from "@/components/decisions/held-answer";
import { WorkItemDecisionCard } from "@/components/work-items/WorkItemDecisionCard";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseThreatPackage } from "@/hooks/api/useCtemCasesApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { safeExternalUrl } from "@/lib/utils";
import { GATE_CARD_STATUS_LABEL, latestGate } from "./case-gates";
import { CaseGateApplyingNotice, GateDecisionAnchor, useCaseGateApplying, useGateDecisionItem } from "./CaseGateDecision";
import { recordGateAnswer } from "./gate-applying";
import { REVIEW_GATE, REVIEW_STAGE_LABEL, reviewAnswerer, reviewDecisionKey, reviewStage } from "./case-review";
import { CaseSectionReason, useHideEmptySection } from "./CaseSectionReason";
import { GateDecisionRecord, caseDateOptions, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";

export function CaseAnalystReview({
  caseId,
  pkg,
  history,
  gates,
  personName,
}: {
  caseId: string;
  pkg: CtemCaseThreatPackage | null | undefined;
  history: readonly CtemCaseEvent[];
  /** The resolved decision records of the case (#1518); absent on an older API. */
  gates?: readonly CtemCaseGateRecord[];
  /** The directory name of a person id, as the case page resolves it. */
  personName?: (id: string) => string | null;
}) {
  const { t_i18n, intl } = useFormatter();
  const { user, isAdmin } = useAuth();
  const gate = latestGate(history, REVIEW_GATE);
  // The decision record wins over the case event: an answered decision never reads as waiting (#1518).
  const record = gateRecordOf(gates, REVIEW_GATE);
  const waiting = record ? record.status === "waiting" : gate?.to === "waited";
  // The decision item, by the record's own work item (#2464), the key only on an API that names none.
  const items = useGateDecisionItem(record, waiting, reviewDecisionKey(caseId));
  // The same post-answer status as every other gate of the case (#4126).
  const applying = useCaseGateApplying(record, waiting);
  const item = items.item;
  const stage = reviewStage(pkg);
  const href = pkg && !pkg.restricted ? safeExternalUrl(pkg.url ?? undefined) : undefined;
  const name = pkg && !pkg.restricted ? pkg.name || t_i18n("Unnamed Grouping") : null;
  const answerer = record?.answered_by
    ? reviewAnswerer(record.answered_by.id)
    : gate?.to === "answered"
      ? reviewAnswerer(gate.reason)
      : null;
  const who =
    answerer?.kind === "person"
      ? (personName?.(answerer.id) ?? t_i18n("a person"))
      : answerer?.kind === "mark"
        ? t_i18n("the analyst's mark in OpenCTI")
        : answerer
          ? t_i18n("a person")
          : null;
  if (useHideEmptySection(!pkg && !gate && !record, "opencti")) return null;

  return (
    <Card data-testid="ctem-case-analyst-review">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.analyst_review}>{t_i18n("Analyst review")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {/* The package keeps one slot, first in the card, above the gate line, the decision record and the
            decision card, whatever the gate state or the history order (#2239). */}
        <div className="flex min-w-0 flex-col gap-1" data-testid="ctem-case-threat-package">
          {stage === "not_started" && !gate && !record ? (
            <CaseSectionReason own={t_i18n(REVIEW_STAGE_LABEL[stage])} source="opencti" icon={CASE_SECTION_ICON.analyst_review} testId="ctem-case-analyst-review-empty" />
          ) : (
            <span className={stage === "not_started" ? "text-default-secondary" : undefined} data-testid="ctem-case-threat-package-stage">
              {t_i18n(REVIEW_STAGE_LABEL[stage])}
            </span>
          )}
          {pkg?.draft_overdue && (
            <span className="flex items-start gap-1 content-compact text-feedback-warning-primary" data-testid="ctem-case-threat-package-overdue">
              <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0" aria-hidden />
              <span>{t_i18n("Still in a draft past the case SLA: validate it in OpenCTI or answer the review")}</span>
            </span>
          )}
          {pkg && (
            <span className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
              {pkg.restricted ? (
                <Button type="button" variant="outline" size="sm" className="gap-1.5" disabled aria-describedby="ctem-case-threat-package-restricted" data-testid="ctem-case-threat-package-button">
                  <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
                  {t_i18n("Open threat package")}
                </Button>
              ) : href ? (
                <Button variant="outline" size="sm" className="gap-1.5" asChild>
                  <a href={href} target="_blank" rel="noopener noreferrer" data-testid="ctem-case-threat-package-link">
                    <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
                    {t_i18n("Open threat package")}
                  </a>
                </Button>
              ) : null}
              {pkg.restricted ? (
                <span id="ctem-case-threat-package-restricted" className="text-default-secondary">
                  {t_i18n("A Grouping exists in OpenCTI: restricted to OpenCTI readers")}
                </span>
              ) : (
                <span className="min-w-0" data-testid="ctem-case-threat-package-name">
                  <TruncatedText text={name ?? ""} className="font-medium" />
                </span>
              )}
              {pkg.at && (
                <span className="ml-auto whitespace-nowrap text-default-secondary">
                  {intl.formatDate(pkg.at, caseDateOptions(pkg.at))}
                </span>
              )}
            </span>
          )}
        </div>
        {record && (
          <GateDecisionRecord
            record={record}
            byLabel={record.answered_by?.name ? null : (gateAnswererName(record, history, personName) ?? who)}
            applying={applying.phase}
            held={holdsAnswer(item)}
            testId="ctem-case-analyst-review-record"
          />
        )}
        <CaseGateApplyingNotice workItemId={record?.work_item_id} applying={applying} testId="ctem-case-analyst-review" />
        {gate && !record && (
          <div className="flex flex-wrap items-baseline gap-x-2" data-testid="ctem-case-analyst-review-gate">
            <span className="font-medium">
              {gate.to === "passed_automatically"
                ? t_i18n("Analyst review skipped by policy")
                : t_i18n(GATE_CARD_STATUS_LABEL[gate.to as keyof typeof GATE_CARD_STATUS_LABEL] ?? gate.to ?? "")}
            </span>
            {gate.to === "passed_automatically" && (
              <span className="text-default-secondary">{t_i18n("The fleet requests the coverage without a person")}</span>
            )}
            {who && <span className="text-default-secondary">{t_i18n("by {name}", { name: who })}</span>}
            {gate.at && (
              <span className="ml-auto whitespace-nowrap text-default-secondary">
                {intl.formatDate(gate.at, caseDateOptions(gate.at))}
              </span>
            )}
          </div>
        )}
        {waiting && !applying.applying && item && (
          <GateDecisionAnchor gate={REVIEW_GATE}>
            <WorkItemDecisionCard item={item} inCase canAnswer={mayAnswerCaseGate(item, user, Boolean(isAdmin))}
                readOnlyNote={t_i18n("Only an administrator or a member of a group whose role carries Decide on CTEM cases can answer this decision.")}
                onAnswered={items.refetch}
                onAnswerSent={({ label }) => recordGateAnswer(item.id, label)}
              />
          </GateDecisionAnchor>
        )}
        {waiting && !applying.applying && !item && !items.isLoading && record?.decision_filed === false && (
          <p className="text-default-secondary" data-testid="ctem-case-analyst-review-not-filed">
            {t_i18n("No review decision was filed, so nobody can answer it yet. The fleet files it the next time it runs this case, or an analyst sets the review label on the Grouping in OpenCTI.")}
          </p>
        )}
        {waiting && !applying.applying && !item && !items.isLoading && record?.decision_filed !== false && (
          <p className="text-default-secondary" data-testid="ctem-case-analyst-review-elsewhere">
            {t_i18n("The review waits for an analyst: the decision is in their Waiting for you list, or they set the review label on the Grouping in OpenCTI.")}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
