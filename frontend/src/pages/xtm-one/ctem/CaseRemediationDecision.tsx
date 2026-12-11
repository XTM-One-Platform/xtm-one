// SPDX-License-Identifier: Apache-2.0

/**
 * The remediation decision of a case (CTEM-17-UI, gate B `ctem.remediation.decision`):
 * decided by policy, waiting for a person, or answered, read from the case's own
 * `gate` events (CTEM-34) and the figure-free option lines of its note. When it
 * waits, the open decision work item (`ctem:remediation:<case>`) is answered on
 * the unified decision card of work items, the one card of every human gate
 * (dev-docs/human-gates.md), never a CTEM card. The figures (cost, expected loss
 * before and after) live only in that item's options, written for the deciding
 * user's OpenCRQ access; a viewer who cannot see the item sees that it waits,
 * and no figure. Left out of the page while the case met no remediation gate
 * and wrote no option (#2786); a waiting decision always shows.
 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CASE_SECTION_ICON, CaseCardTitleText, CaseIcon } from "./case-icons";
import { WorkItemDecisionCard } from "@/components/work-items/WorkItemDecisionCard";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import type { CtemCaseEvent, CtemCaseGateRecord } from "@/hooks/api/useCtemCasesApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import {
  GATE_CARD_STATUS_LABEL,
  GATE_REASON_LABEL,
  REMEDIATION_GATE,
  freeTextAnswer,
  gateReason,
  latestGate,
  parseRemediationOption,
  remediationDecidedLabel,
  remediationDecisionKey,
  remediationOptionLines,
} from "./case-gates";
import { useHideEmptySection } from "./CaseSectionReason";
import { CaseGateApplyingNotice, GateDecisionAnchor, useCaseGateApplying, useGateDecisionItem } from "./CaseGateDecision";
import { GateDecisionRecord, caseDateOptions, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";
import { recordGateAnswer } from "./gate-applying";
import { RemediationOptionCards } from "./RemediationOptionCards";

export function CaseRemediationDecision({
  caseId,
  history,
  gates,
  personName,
}: {
  caseId: string;
  history: readonly CtemCaseEvent[];
  /** The resolved decision records of the case (#1518); absent on an older API. */
  gates?: readonly CtemCaseGateRecord[];
  /** The directory name of a person id, as the case page resolves it. */
  personName?: (id: string) => string | null;
}) {
  const { t_i18n, intl } = useFormatter();
  const { user, isAdmin } = useAuth();
  const gate = latestGate(history, REMEDIATION_GATE);
  // The decision record wins over the case event: an answered decision never reads as waiting (#1518).
  const record = gateRecordOf(gates, REMEDIATION_GATE);
  const waiting = record ? record.status === "waiting" : gate?.to === "waited";
  // The decision item, by the record's own work item (#2464), the key only on an API that names none.
  const items = useGateDecisionItem(record, waiting, remediationDecisionKey(caseId));
  const item = items.item;
  // The same post-answer status as every other gate of the case (#4126): driven by the case's runs.
  const applying = useCaseGateApplying(record, waiting);
  const options = remediationOptionLines(history).map(parseRemediationOption);
  // The option the decision chose, by the record (else the case event); a free-text answer chose none.
  const decided = record ? record.status === "answered" || record.status === "passed_automatically" : gate?.to === "answered" || gate?.to === "passed_automatically";
  const chosenRaw = record?.option?.key ?? (decided ? gate?.evidence : null) ?? null;
  const chosenKey = chosenRaw && !freeTextAnswer(chosenRaw) ? chosenRaw : null;
  // By the option line's key, else (the markdown note writes no key, #4361) the record's label or the note's headline.
  const chosenLabel = chosenKey
    ? options.find((o) => o.key.toLowerCase() === chosenKey.toLowerCase())?.label ??
      record?.option?.label ??
      (decided ? remediationDecidedLabel(history) : null)
    : null;
  // Who answered: their directory name, else "a person", never the raw id.
  const who = gate?.to === "answered" ? ((gate.reason && personName?.(gate.reason)) || t_i18n("a person")) : null;
  const why = gate ? gateReason(gate.reason, gate.to) : null;
  const [optionsOpen, setOptionsOpen] = useState(false);
  if (useHideEmptySection(!record && !gate && options.length === 0)) return null;

  return (
    <Card data-testid="ctem-case-remediation">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.remediation_decision}>{t_i18n("Remediation decision")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {record ? (
          <GateDecisionRecord
            record={record}
            byLabel={gateAnswererName(record, history, personName)}
            optionLabel={chosenLabel}
            applying={applying.phase}
            // Once decided, the options are not drawn on the card (#4805): the decision line names the chosen one,
            // the full options stay one click away.
            details={
              decided && options.length > 0 ? (
                <RemediationOptionCards options={options} chosenKey={chosenKey} chosenLabel={chosenLabel} decided />
              ) : null
            }
            testId="ctem-case-remediation-record"
          />
        ) : !gate ? null : (
          <div className="flex flex-wrap items-baseline gap-x-2" data-testid="ctem-case-remediation-outcome">
            <span className="font-medium">
              {gate.to === "passed_automatically"
                ? t_i18n("Decided by policy")
                : t_i18n(GATE_CARD_STATUS_LABEL[gate.to as keyof typeof GATE_CARD_STATUS_LABEL])}
            </span>
            {gate.evidence && (
              <span>
                {freeTextAnswer(gate.evidence)
                  ? t_i18n("Answered in free text")
                  : chosenLabel ?? t_i18n("Option {option}", { option: gate.evidence })}
              </span>
            )}
            {who && <span className="text-default-secondary">{t_i18n("by {name}", { name: who })}</span>}
            {why && (
              <span className="text-default-secondary" data-testid="ctem-case-remediation-why">
                {t_i18n(GATE_REASON_LABEL[why.kind], { runbook: why.runbook ?? "" })}
              </span>
            )}
            {gate.at && (
              <span className="ml-auto whitespace-nowrap text-default-secondary">
                {intl.formatDate(gate.at, caseDateOptions(gate.at))}
              </span>
            )}
          </div>
        )}
        <CaseGateApplyingNotice workItemId={record?.work_item_id} applying={applying} testId="ctem-case-remediation" />
        {waiting && !applying.applying && item && (
          <GateDecisionAnchor gate={REMEDIATION_GATE}>
            <WorkItemDecisionCard item={item} inCase canAnswer={mayAnswerCaseGate(item, user, Boolean(isAdmin))}
                readOnlyNote={t_i18n("Only an administrator or a member of a group with View and decide can answer this decision.")}
                onAnswered={items.refetch}
                onAnswerSent={({ label }) => recordGateAnswer(item.id, label)}
              />
          </GateDecisionAnchor>
        )}
        {waiting && !applying.applying && !item && !items.isLoading && record?.decision_filed === false && (
          <p className="text-default-secondary" data-testid="ctem-case-remediation-not-filed">
            {t_i18n("No remediation decision was filed, so nobody can answer it yet. The fleet files it the next time it runs this case.")}
          </p>
        )}
        {waiting && !applying.applying && !item && !items.isLoading && record?.decision_filed !== false && (
          <p className="text-default-secondary" data-testid="ctem-case-remediation-elsewhere">
            {t_i18n("A person decides it: the decision is in their Waiting for you list.")}
          </p>
        )}
        {/* While a person can answer, the decision card lists the options; once decided they sit behind Details
            (#4805): the record's, or this one on an API with no record; otherwise they read as cards. */}
        {options.length > 0 && !decided && !(waiting && item && !applying.applying) && (
          <RemediationOptionCards options={options} chosenKey={chosenKey} chosenLabel={chosenLabel} decided={decided} />
        )}
        {options.length > 0 && decided && !record && (
          <div className="flex min-w-0 flex-col gap-1.5">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 gap-1 self-start px-1 text-default-secondary"
              aria-expanded={optionsOpen}
              onClick={() => setOptionsOpen((value) => !value)}
              data-testid="ctem-case-remediation-options-toggle"
            >
              <CaseIcon name={optionsOpen ? "chevron-up" : "chevron-down"} />
              {optionsOpen ? t_i18n("Hide details") : t_i18n("Details")}
            </Button>
            {optionsOpen && <RemediationOptionCards options={options} chosenKey={chosenKey} chosenLabel={chosenLabel} decided />}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
