// SPDX-License-Identifier: Apache-2.0

/**
 * The validation of a case (CTEM-12-UI, gate A `ctem.validation.non_readonly`), in numbered steps like the
 * Remediation section (#7475): the exposure proof, the validation decision, the re-test. A step with
 * nothing in it is left out, and the checks older than the last reopening fold under "Earlier checks". The decision is
 * passed automatically at the fleet's level, or waits on the unified work-item decision card
 * (dev-docs/human-gates.md), never a CTEM card; one a newer conclusive check contradicts says so. The
 * platform never classifies an inject (#1810). Read from the case's own
 * validation references and `gate` events. Left out of the page while the case
 * has no validation, no gate A event and no scenario (#2786), unless OpenAEV is
 * not connected: then it says so, with Connect.
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { holdsAnswer } from "@/components/decisions/held-answer";
import { WorkItemDecisionCard } from "@/components/work-items/WorkItemDecisionCard";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseScenario, CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useWorkItems } from "@/hooks/api/useWorkItemApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { GATE_CARD_STATUS_LABEL, latestGate } from "./case-gates";
import { VALIDATION_GATE, autoPassReason, checksByStep, chosenOptionLabel, isContradicted, untestedReasons, validationDecisionKey } from "./case-validation";
import { CaseSectionReason, useHideEmptySection } from "./CaseSectionReason";
import { CaseGateApplyingNotice, GateDecisionAnchor, useCaseGateApplying, useGateDecisionItem } from "./CaseGateDecision";
import { recordGateAnswer } from "./gate-applying";
import { CASE_SECTION_ICON, CaseCardTitleText, CaseIcon } from "./case-icons";
import { GateDecisionRecord, caseDateOptions, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";
import { ToneBadge } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import { safeExternalUrl } from "@/lib/utils";
import { CaseChecks, OpenScenarioButton } from "./CaseChecks";
import { CaseDetailsDisclosure } from "./CaseDetailsDisclosure";
import { CaseFlowStep } from "./CaseFlowStep";
import { CaseNextCheckLine } from "./case-next-check";
import { useLoopOff } from "./use-loop-off";

/** The steps of the validation, in reading order (#7475). @i18n-keys */
const STEP_TITLE = {
  exposure: "Exposure proof",
  decision: "Validation decision",
  // Never "after the fix": a check newer than the proof is a re-test on a case with no fix yet too.
  retest: "Re-test",
} as const;

export function CaseValidation({
  caseId,
  validations,
  history,
  gates,
  personName,
  scenario,
  caseState,
  nextCheck,
  stalledSince,
  contradiction,
  remediationKind,
}: {
  /** #7475: the newest conclusive check proves the exposure after a decision closed the case. */
  contradiction?: { closed_at: string; check_at: string } | null;
  /** What fixes the case: it says what an inconclusive check lacked (#7475). */
  remediationKind?: string | null;
  caseId: string;
  /** The case's state: the next-check line is drawn while it is `validating` (#4802). */
  caseState?: string;
  /** The case's armed loop reminder (`next_check` of the case read, #4309). */
  nextCheck?: CtemCaseSummary["next_check"];
  /** When the case sweep found the case waiting on nobody (#1736). */
  stalledSince?: string | null;
  validations: CtemCaseSummary["validations"];
  /** The OpenAEV scenario of the validation (#2468); absent or null when none is recorded. */
  scenario?: CtemCaseScenario | null;
  history: readonly CtemCaseEvent[];
  /** The resolved decision records of the case (#1518); absent on an older API. */
  gates?: readonly CtemCaseGateRecord[];
  /** The directory name of a person id, as the case page resolves it. */
  personName?: (id: string) => string | null;
}) {
  const { t_i18n, intl } = useFormatter();
  const { user, isAdmin } = useAuth();
  const checks = checksByStep(validations);
  const rows = validations?.length ?? 0;
  const gate = latestGate(history, VALIDATION_GATE);
  // The decision record wins over the case event: an answered decision never reads as waiting (#1518).
  const record = gateRecordOf(gates, VALIDATION_GATE);
  const waiting = record ? record.status === "waiting" : gate?.to === "waited";
  const answered = !record && gate?.to === "answered";
  // The open decision while it waits, by the record's own work item (#2464), the
  // key only on an API that names none; the closed one once answered (its option labels).
  const open = useGateDecisionItem(record, waiting, validationDecisionKey(caseId));
  // The same post-answer status as every other gate of the case (#4126).
  const applying = useCaseGateApplying(record, waiting);
  const items = useWorkItems({ correlation_key: validationDecisionKey(caseId), open_only: false, limit: 1 }, answered && !!gate?.evidence);
  const item = open.item;
  const chosen = answered ? chosenOptionLabel(items.data?.[0], gate?.evidence) : null;
  const auto = autoPassReason(gate?.to);
  const who = answered && gate ? ((gate.reason && personName?.(gate.reason)) || t_i18n("a person")) : null;
  // The scenario link, as the threat package's (#2468): only for an OpenAEV reader, only a safe URL.
  const scenarioHref = scenario && !scenario.restricted ? safeExternalUrl(scenario.url ?? undefined) : undefined;
  const untested = scenario?.playable === false ? untestedReasons(scenario, t_i18n) : [];
  const missing = untested.length > 0 ? untested : null;
  const validating = caseState === "validating";
  // No fleet runs here: nothing is missing when no check is scheduled (#7345).
  const loopOff = useLoopOff();
  const showNext = validating && Boolean(nextCheck?.due_at || (stalledSince && !loopOff));
  if (useHideEmptySection(rows === 0 && !gate && !record && !scenario && !showNext, "openaev")) return null;

  // #7475: the case's own scenario sits with the decision it was launched on; a check that ran it has its own button.
  const ranByCheck = !!scenario?.scenario_id && (validations ?? []).some((v) => v.link?.type === "scenario" && v.link.url.includes(scenario.scenario_id ?? ""));
  const scenarioButton = scenarioHref && !ranByCheck;
  const scenarioBlock = scenario && (scenarioButton || missing !== null) && (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="ctem-case-validation-scenario">
      {scenarioButton && <OpenScenarioButton href={scenarioHref} platform="openaev" testId="ctem-case-scenario-link" />}
      {missing !== null && (
        <ToneBadge tone="yellow" icon={<CaseIcon name="triangle-alert" />} data-testid="ctem-case-scenario-not-playable">
          {t_i18n("{total, plural, one {Not playable: {playable} of # technique can run} other {Not playable: {playable} of # techniques can run}}", {
            playable: scenario.techniques_playable ?? 0,
            total: scenario.techniques_total ?? 0,
          })}
        </ToneBadge>
      )}
      {/* The reasons wrap under the short badge (#5355 UX r1): a long locale never pushes the badge past the card. */}
      {missing !== null && (
        <p className="basis-full min-w-0 break-words content-compact text-default-secondary" data-testid="ctem-case-scenario-untested-reasons">
          {intl.formatList(missing, { type: "conjunction" })}
        </p>
      )}
    </div>
  );
  const decided = !!record || !!gate;
  // Each step's number among the steps shown, in reading order.
  const steps = [checks.exposure.length > 0, decided, checks.retest.length > 0];
  const stepNumber = (step: number) => steps.slice(0, step + 1).filter(Boolean).length;
  const contradicted = !waiting && isContradicted(record ? (record.answered_at ?? record.passed_at) : gate?.at, contradiction);
  const decision = (
    <>
      {record && (
        <GateDecisionRecord
          record={record}
          byLabel={gateAnswererName(record, history, personName)}
          applying={applying.phase}
          held={holdsAnswer(item)}
          testId="ctem-case-validation-record"
        />
      )}
      <CaseGateApplyingNotice workItemId={record?.work_item_id} applying={applying} testId="ctem-case-validation" />
      {gate && !record && (
        <div className="flex flex-wrap items-baseline gap-x-2" data-testid="ctem-case-validation-gate">
          <span className="font-medium">
            {t_i18n(GATE_CARD_STATUS_LABEL[gate.to as keyof typeof GATE_CARD_STATUS_LABEL] ?? gate.to ?? "")}
          </span>
          {auto === "fleet_runs" && <span className="text-default-secondary">{t_i18n("The fleet runs this gate without a person")}</span>}
          {gate.evidence && (
            <span data-testid="ctem-case-validation-option">
              {chosen
                ? t_i18n("Option {option}: {label}", { option: gate.evidence, label: chosen })
                : t_i18n("Option {option}", { option: gate.evidence })}
            </span>
          )}
          {who && <span className="text-default-secondary">{t_i18n("by {name}", { name: who })}</span>}
          {gate.at && (
            <span className="ml-auto whitespace-nowrap text-default-secondary">{intl.formatDate(gate.at, caseDateOptions(gate.at))}</span>
          )}
        </div>
      )}
    </>
  );
  return (
    <Card data-testid="ctem-case-validation">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.validation}>{t_i18n("Validation")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {!decided && scenarioBlock}
        {/* The next check of a case under validation (#4802): the armed reminder, else the stall the sweep raised; nothing when neither. */}
        {showNext && (
          <div className="flex min-w-0" data-testid="ctem-case-validation-next">
            {nextCheck?.due_at ? (
              <CaseNextCheckLine c={{ state: "validating", next_check: nextCheck }} className="content-base" iconClassName="mt-0.5" wrap="whole" />
            ) : (
              <span className="inline-flex min-w-0 items-center gap-1.5 text-feedback-warning-primary" data-testid="ctem-case-validation-stalled">
                <CaseIcon name="triangle-alert" />
                <TruncatedText
                  text={t_i18n("No check is scheduled and nothing waits on a person since {date}", {
                    date: intl.formatDate(stalledSince ?? "", { dateStyle: "medium", timeStyle: "short" }),
                  })}
                />
              </span>
            )}
          </div>
        )}
        {rows === 0 && !decided && (
          <CaseSectionReason
            own={t_i18n("Checks in OpenAEV that prove whether the exposure is real, once the case is prioritized.")}
            source="openaev"
            icon={CASE_SECTION_ICON.validation}
            testId="ctem-case-validation-empty"
          />
        )}
        {steps.some(Boolean) && (
          <ol className="flex min-w-0 flex-col gap-4" aria-label={t_i18n("Validation")}>
            {checks.exposure.length > 0 && (
              <CaseFlowStep index={stepNumber(0)} title={t_i18n(STEP_TITLE.exposure)} testId="ctem-case-validation-step-exposure">
                <CaseChecks checks={checks.exposure} label={t_i18n(STEP_TITLE.exposure)} remediationKind={remediationKind} />
              </CaseFlowStep>
            )}
            {decided && (
              <CaseFlowStep index={stepNumber(1)} title={t_i18n(STEP_TITLE.decision)} testId="ctem-case-validation-step-decision">
                {scenarioBlock}
                {contradicted && contradiction ? (
                  <div className="flex min-w-0 flex-col gap-2" data-testid="ctem-case-validation-contradicted">
                    <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                      <ToneBadge tone="neutral" icon={<CaseIcon name="history" />}>
                        {t_i18n("No longer current")}
                      </ToneBadge>
                      <span className="min-w-0 break-words">
                        {t_i18n("A newer check, on {date}, proves the exposure and contradicts this decision.", {
                          date: intl.formatDate(contradiction.check_at, caseDateOptions(contradiction.check_at)),
                        })}
                      </span>
                    </span>
                    <CaseDetailsDisclosure
                      label={t_i18n("Show the earlier decision")}
                      hideLabel={t_i18n("Hide the earlier decision")}
                      toggleTestId="ctem-case-validation-decision-toggle"
                    >
                      {decision}
                    </CaseDetailsDisclosure>
                  </div>
                ) : (
                  decision
                )}
        {waiting && !applying.applying && item && (
          <GateDecisionAnchor gate={VALIDATION_GATE}>
            <WorkItemDecisionCard item={item} inCase canAnswer={mayAnswerCaseGate(item, user, Boolean(isAdmin))}
                readOnlyNote={t_i18n("Only an administrator or a member of a group whose role carries Decide on CTEM cases can answer this decision.")}
                onAnswered={open.refetch}
                onAnswerSent={({ label }) => recordGateAnswer(item.id, label)}
              />
          </GateDecisionAnchor>
        )}
        {waiting && !applying.applying && !item && !open.isLoading && record?.decision_filed === false && (
          <p className="text-default-secondary" data-testid="ctem-case-validation-not-filed">
            {t_i18n("No validation decision was filed, so nobody can answer it yet. The fleet files it the next time it runs this case.")}
          </p>
        )}
        {waiting && !applying.applying && !item && !open.isLoading && record?.decision_filed !== false && (
          <p className="text-default-secondary" data-testid="ctem-case-validation-elsewhere">
            {t_i18n("The validation waits for a person: the decision is in their Waiting for you list.")}
          </p>
        )}
              </CaseFlowStep>
            )}
            {checks.retest.length > 0 && (
              <CaseFlowStep index={stepNumber(2)} title={t_i18n(STEP_TITLE.retest)} testId="ctem-case-validation-step-retest">
                <CaseChecks checks={checks.retest} label={t_i18n(STEP_TITLE.retest)} remediationKind={remediationKind} />
              </CaseFlowStep>
            )}
          </ol>
        )}
        {checks.earlier.length > 0 && (
          <CaseDetailsDisclosure
            label={t_i18n("Earlier checks ({count})", { count: checks.earlier.length })}
            hideLabel={t_i18n("Hide earlier checks")}
            toggleTestId="ctem-case-validation-earlier-toggle"
            panelTestId="ctem-case-validation-earlier"
          >
            <p className="text-default-secondary">{t_i18n("Made before the case was last reopened.")}</p>
            <CaseChecks checks={checks.earlier} label={t_i18n("Earlier checks")} remediationKind={remediationKind} />
          </CaseDetailsDisclosure>
        )}
      </CardContent>
    </Card>
  );
}
