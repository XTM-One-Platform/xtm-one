// SPDX-License-Identifier: Apache-2.0

/**
 * The "Remediation" flow of a case page (#2061, one flow since #5346, Sam 13 Dec 2026: "read this as a human"):
 * the steps read top to bottom, each decided gate as its one-line "Decision taken" tile:
 *
 * 1. Fix chosen: the remediation decision (`ctem.remediation.decision`), and the detection rules still drafted;
 * 2. Ticket: the Mobilize decision (`ctem.mobilize`) and the ticket the case holds;
 * 3. Production change: its decision (`ctem.production_change`) and, one tile per push, what was deployed: each
 *    detection rule once (chip, technique, severity, rule id, state) and the revert in words, never a tool name;
 * 4. Re-test: the re-test the loop started once the ticket was done.
 *
 * A step with nothing to show is left out; the whole card is left out while no step has anything (#2786).
 * The open decision cards of the case keyed outside the gate catalog (#5740) sit in the step they block: a PIR desk
 * card under Fix chosen, a rule's production change or a detection gap under Production change, an execution
 * fault under Re-test, as tabs when a step holds several (`CaseDecisionCards`).
 */
import type * as React from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type {
  CtemCaseDecisionCard,
  CtemCaseDetectionRule,
  CtemCaseEvent,
  CtemCaseGateRecord,
  CtemCaseTicket,
  CtemTicketingTarget,
} from "@/hooks/api/useCtemCasesApi";
import { isCaseDecisionCard } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { CASE_SECTION_ICON, CaseCardTitleText, CaseFactChip } from "./case-icons";
import {
  APPLIED_CHANGE_KIND_LABEL,
  MOBILIZATION_GATES,
  appliedChanges,
  changeSystem,
  deployedRules,
  draftedOnly,
  humanRevert,
  idsInWords,
  pushIsAlertOnly,
  type AppliedChange,
  type DeployedRule,
} from "./case-mobilization";
import { REMEDIATION_GATE, latestGate, remediationOptionLines } from "./case-gates";
import { CaseDecisionCards, CaseRelatedIntelligence } from "./CaseDecisionCards";
import { CaseDeployedRules, CaseDraftedRules } from "./CaseDetectionRules";
import { CaseGateDecision } from "./CaseGateDecision";
import { CaseRemediationDecision } from "./CaseRemediationDecision";
import { useHideEmptySection } from "./CaseSectionReason";
import { CaseTicketChip } from "./case-ticket";
import { CaseIntegrationChip } from "./cases-shared";
import { caseDateOptions, gateRecordOf } from "./GateDecisionRecord";

/** The ids shown before "+N more" on a push that is not a set of rules. */
const IDS_SHOWN = 8;

function FlowStep({ index, title, testId, children }: { index: number; title: string; testId: string; children: React.ReactNode }) {
  return (
    <li className="flex min-w-0 gap-3" data-testid={testId}>
      <span
        aria-hidden
        className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-full border border-elevation-subtle content-caption text-default-secondary"
      >
        {index}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-2">
        <span className="font-medium">{title}</span>
        {children}
      </div>
    </li>
  );
}

/** One push, one tile (#5346): its kind, the system it went to, the date, what it deployed, and how to undo it. */
function AppliedChangeRow({ change, rules }: { change: AppliedChange; rules: DeployedRule[] }) {
  const { t_i18n, intl } = useFormatter();
  const system = changeSystem(change);
  const isRules = change.kind === "detection_rule" && rules.length > 0;
  const shown = change.ids.slice(0, IDS_SHOWN);
  const more = change.ids.length - shown.length;
  const revert = isRules
    ? t_i18n("Disable or delete rules {ids} in {system}", { ids: idsInWords(change.ids), system })
    : humanRevert(change.rollback);
  return (
    <li className="flex min-w-0 flex-col gap-2 rounded-sm border border-elevation-subtle-soft p-3" data-testid="ctem-case-applied-change">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <CaseFactChip icon={CASE_SECTION_ICON.mobilization} tone="blue" testId="ctem-case-applied-change-kind">
          {change.kind ? t_i18n(APPLIED_CHANGE_KIND_LABEL[change.kind]) : t_i18n("Applied change")}
        </CaseFactChip>
        {system && <CaseIntegrationChip system={system} testId="ctem-case-applied-change-integration" />}
        {change.at && (
          <span className="ml-auto whitespace-nowrap text-default-secondary">{intl.formatDate(change.at, caseDateOptions(change.at))}</span>
        )}
      </div>
      {isRules ? (
        <CaseDeployedRules rules={rules} alertOnly={pushIsAlertOnly(change)} />
      ) : (
        shown.length > 0 && (
          <span className="flex flex-wrap items-center gap-1" data-testid="ctem-case-applied-change-ids">
            {shown.map((id) => (
              <code key={id} className="rounded-sm border border-elevation-subtle bg-elevation-default px-2 font-mono-plex content-caption break-all">
                {id}
              </code>
            ))}
            {more > 0 && (
              <span className="text-default-secondary" data-testid="ctem-case-applied-change-more">
                {t_i18n("+{count} more", { count: more })}
              </span>
            )}
          </span>
        )
      )}
      {revert && (
        <span className="text-default-secondary" data-testid="ctem-case-applied-change-rollback">
          {t_i18n("To undo: {revert}", { revert })}
        </span>
      )}
    </li>
  );
}

export function CaseMobilization({
  caseId,
  history,
  tickets,
  ticketing,
  gates,
  rules,
  personName,
  decisions,
}: {
  caseId: string;
  history: readonly CtemCaseEvent[];
  tickets: readonly CtemCaseTicket[] | undefined;
  ticketing?: CtemTicketingTarget;
  /** The resolved decision records of the case (#1518); absent on an older API. */
  gates?: readonly CtemCaseGateRecord[];
  /** The detection rules drafted on the case (#5194). */
  rules?: readonly CtemCaseDetectionRule[] | null;
  /** The directory name of a person id, as the case page resolves it. */
  personName?: (id: string) => string | null;
  /** The open decision cards keyed outside the gate catalog (#5740); absent on an older API. */
  decisions?: readonly CtemCaseDecisionCard[];
}) {
  const { t_i18n, intl } = useFormatter();
  // #5875: a PIR desk hunt card is a decision of its hunting case (the Fix chosen step); a filing card decides a
  // filing outside cases, listed below the steps as related intelligence.
  const intelligence = (decisions ?? []).filter((d) => !isCaseDecisionCard(d));
  const fixCards = (decisions ?? []).filter((d) => d.family === "pir_desk" && isCaseDecisionCard(d));
  const productionCards = (decisions ?? []).filter((d) => d.family === "rule_change" || d.family === "detection_gap");
  const retestCards = (decisions ?? []).filter((d) => d.family !== "pir_desk" && !productionCards.includes(d));
  const changes = appliedChanges(history);
  const deployedByChange = changes.map((change) => (change.kind === "detection_rule" ? deployedRules(change, rules) : []));
  const drafted = draftedOnly(rules, deployedByChange.flat());
  const mobilize = gateRecordOf(gates, MOBILIZATION_GATES[0]);
  const production = gateRecordOf(gates, MOBILIZATION_GATES[1]);
  const hasTicket = (tickets ?? []).some((t) => !t.sync?.retired_at);
  const retest = history.filter((e) => e.kind === "retest_requested").sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""))[0] ?? null;
  const hasFix =
    !!latestGate(history, REMEDIATION_GATE) || !!gateRecordOf(gates, REMEDIATION_GATE) || remediationOptionLines(history).length > 0;
  const fixShown = hasFix || drafted.length > 0 || fixCards.length > 0;
  const productionShown = !!production || changes.length > 0 || productionCards.length > 0;
  const retestShown = !!retest || retestCards.length > 0;
  const empty = !fixShown && !mobilize && !hasTicket && !productionShown && !retestShown && intelligence.length === 0;
  if (useHideEmptySection(empty)) return null;

  // Each step's number among the steps shown, in reading order.
  const shown = [fixShown, !!mobilize || hasTicket, productionShown, retestShown];
  const stepNumber = (step: number) => shown.slice(0, step + 1).filter(Boolean).length;
  return (
    <Card data-testid="ctem-case-mobilization">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.remediation_decision}>{t_i18n("Remediation")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="content-base">
        <ol className="flex min-w-0 flex-col gap-4" aria-label={t_i18n("Remediation")}>
          {fixShown && (
            <FlowStep index={stepNumber(0)} title={t_i18n("Fix chosen")} testId="ctem-case-flow-fix">
              {(hasFix || drafted.length > 0) && (
                <CaseRemediationDecision caseId={caseId} history={history} gates={gates} personName={personName}>
                  <CaseDraftedRules rules={drafted} />
                </CaseRemediationDecision>
              )}
              <CaseDecisionCards decisions={fixCards} />
            </FlowStep>
          )}
          {(mobilize || hasTicket) && (
            <FlowStep index={stepNumber(1)} title={t_i18n("Ticket")} testId="ctem-case-flow-ticket">
              {mobilize && <CaseGateDecision record={mobilize} history={history} personName={personName} testId="ctem-case-mobilization-gate-mobilize" />}
              {hasTicket && (
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <CaseTicketChip tickets={tickets} ticketing={ticketing} />
                </div>
              )}
            </FlowStep>
          )}
          {productionShown && (
            <FlowStep index={stepNumber(2)} title={t_i18n("Production change")} testId="ctem-case-flow-production">
              <CaseDecisionCards decisions={productionCards} />
              {production && (
                <CaseGateDecision record={production} history={history} personName={personName} testId="ctem-case-mobilization-gate-production-change" />
              )}
              {changes.length > 0 && (
                <ul className="flex min-w-0 flex-col gap-2" aria-label={t_i18n("Applied changes")}>
                  {changes.map((change, i) => (
                    <AppliedChangeRow key={`${change.at ?? ""}-${i}`} change={change} rules={deployedByChange[i]} />
                  ))}
                </ul>
              )}
            </FlowStep>
          )}
          {retestShown && (
            <FlowStep index={stepNumber(3)} title={t_i18n("Re-test")} testId="ctem-case-flow-retest">
              {retest && (
                <span className="flex min-w-0 flex-wrap items-center gap-2">
                  <span>{t_i18n("Re-test started: the ticket is done")}</span>
                  {retest.at && <span className="ml-auto whitespace-nowrap text-default-secondary">{intl.formatDate(retest.at, caseDateOptions(retest.at))}</span>}
                </span>
              )}
              <CaseDecisionCards decisions={retestCards} />
            </FlowStep>
          )}
        </ol>
        <CaseRelatedIntelligence cards={intelligence} />
      </CardContent>
    </Card>
  );
}
