// SPDX-License-Identifier: Apache-2.0

/**
 * The validation of a case (CTEM-12-UI, gate A `ctem.validation.non_readonly`):
 * the order the target asset groups were tested in, and gate A: passed
 * automatically at the fleet's level, or the waiting decision on the unified
 * work-item decision card (dev-docs/human-gates.md), never a CTEM card. The
 * platform never classifies an inject (#1810). Read from the case's own
 * validation references and `gate` events. Left out of the page while the case
 * has no validation, no gate A event and no scenario (#2786), unless OpenAEV is
 * not connected: then it says so, with Connect.
 */
import { Icon, type IconName } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { holdsAnswer } from "@/components/decisions/held-answer";
import { WorkItemDecisionCard } from "@/components/work-items/WorkItemDecisionCard";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseScenario, CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useWorkItems } from "@/hooks/api/useWorkItemApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { GATE_CARD_STATUS_LABEL, latestGate } from "./case-gates";
import { BY_PERSON, VALIDATION_GATE, autoPassReason, chosenOptionLabel, latestValidations, untestedReasons, validationDecisionKey } from "./case-validation";
import { CaseSectionReason, useHideEmptySection } from "./CaseSectionReason";
import { CaseGateApplyingNotice, GateDecisionAnchor, useCaseGateApplying, useGateDecisionItem } from "./CaseGateDecision";
import { recordGateAnswer } from "./gate-applying";
import { CASE_FACT_ICON, CASE_SECTION_ICON, CaseCardTitleText, CaseIcon } from "./case-icons";
import { GateDecisionRecord, caseDateOptions, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";
import { ToneBadge, type HotTone } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import { safeExternalUrl } from "@/lib/utils";
import { namedRunGroups, splitValidationNote, validationProgress, validationScopeLine } from "./validation-sample";
import MarkdownText from "@/components/custom-dashboard/charts/MarkdownText";
import { CaseDetailsDisclosure } from "./CaseDetailsDisclosure";
import { validationProviderKey, validationProviderName } from "./validation-provider";
import { CaseNextCheckLine } from "./case-next-check";
import { isExposureProof } from "./case-validation";
import { useLoopOff } from "./use-loop-off";

/**
 * The result word of an initial exposure proof (#4802): the read that found the weakness before any fix,
 * never a re-test, so a failed proof reads as the exposure it confirms. @i18n-keys
 */
const EXPOSURE_RESULT_LABEL = {
  failed: "Exposure confirmed",
  pending: "Pending",
  inconclusive: "Inconclusive",
} as const;

/** The result word of a validation reference, translated where drawn. @i18n-keys */
const RESULT_LABEL = {
  passed: "Passed",
  not_exposed: "Not exposed",
  failed: "Failed",
  pending: "Pending",
  inconclusive: "Inconclusive",
} as const;

/** The badge word of a re-test whose platform never confirmed that it started (#6849). @i18n-keys */
const START_NOT_CONFIRMED = { label: "Start not confirmed" } as const;

const RESULT_TONE: Record<keyof typeof RESULT_LABEL, HotTone> = {
  passed: "green",
  not_exposed: "green",
  failed: "red",
  pending: "yellow",
  // A pass that proves nothing (#1692): no verdict colour.
  inconclusive: "neutral",
};

/**
 * The word of an inconclusive pass, with the result the check reported (#2466):
 * "clean but not proof" never reads like "failed" or "no data". @i18n-keys
 */
const REPORTED_INCONCLUSIVE_LABEL = {
  passed: "Passed, not conclusive",
  not_exposed: "Not exposed, not conclusive",
} as const;

/** The result a validation reference is drawn with: an exposure proof that is not conclusive confirms nothing (#6700). */
function shownResult<V extends { result: string; conclusive?: boolean | null; evidence_type?: string }>(v: V): V["result"] | "inconclusive" {
  return isExposureProof(v) && v.result === "failed" && v.conclusive === false ? "inconclusive" : v.result;
}

/** The badge word of a validation reference: the reported result kept on an inconclusive pass (#2466). */
function resultLabel(v: { result: string; reported_result?: string; evidence_type?: string; run?: { state?: string; reported?: string } | null }): string | null {
  if (validationProgress(v) === "unconfirmed") return START_NOT_CONFIRMED.label;
  // The platform itself answered "inconclusive" (#6849): nothing passed.
  if (v.result === "inconclusive" && v.run?.reported === "inconclusive") return RESULT_LABEL.inconclusive;
  if (isExposureProof(v) && v.result in EXPOSURE_RESULT_LABEL) return EXPOSURE_RESULT_LABEL[v.result as keyof typeof EXPOSURE_RESULT_LABEL];
  if (v.result === "inconclusive" && v.reported_result && v.reported_result in REPORTED_INCONCLUSIVE_LABEL) {
    return REPORTED_INCONCLUSIVE_LABEL[v.reported_result as keyof typeof REPORTED_INCONCLUSIVE_LABEL];
  }
  return v.result in RESULT_LABEL ? RESULT_LABEL[v.result as keyof typeof RESULT_LABEL] : null;
}

/**
 * The note of a validation run (#4805, change 9): a structured note (bold outcome, fact bullets) as safe markdown,
 * the outcome and three bullets shown, the rest behind Details; a plain note as it was typed, on one line.
 */
function ValidationNote({ note }: { note: string }) {
  const parts = splitValidationNote(note);
  if (!parts.structured) {
    return (
      <span className="min-w-0 text-default-secondary" data-testid="ctem-case-validation-note">
        <TruncatedText text={note} />
      </span>
    );
  }
  return (
    <div className="flex min-w-0 flex-col gap-1" data-testid="ctem-case-validation-note" data-structured="">
      <MarkdownText text={parts.head} className="[&_p]:my-0 [&_ul]:my-0" htmlAsText />
      {parts.rest && (
        <CaseDetailsDisclosure toggleTestId="ctem-case-validation-note-toggle" panelTestId="ctem-case-validation-note-details">
          <MarkdownText text={parts.rest} className="[&_p]:my-0 [&_ul]:my-0" htmlAsText testId="ctem-case-validation-note-rest" />
        </CaseDetailsDisclosure>
      )}
    </div>
  );
}

/** What a pass the case was reopened after still says (#7343): of no device, or not of some. @i18n-keys */
const BEFORE_REOPENING_HINT = {
  whole: "The case was reopened after this check, so it no longer proves the fix.",
  some: "The case was reopened for some of its devices after this check, so it no longer proves the fix on them.",
} as const;

/** What a person's own validation rests on, as they gave it: a link when it is a web address (#7345). */
function PersonReference({ reference }: { reference: string }) {
  const { t_i18n } = useFormatter();
  const href = safeExternalUrl(reference);
  const text = <TruncatedText text={t_i18n("Reference: {ref}", { ref: reference })} />;
  return (
    <span className="flex min-w-0" data-testid="ctem-case-validation-reference">
      {href ? (
        <a href={href} target="_blank" rel="noopener noreferrer" className="inline-flex min-w-0 items-center gap-1 text-accent hover:underline">
          {text}
          <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
        </a>
      ) : (
        text
      )}
    </span>
  );
}

/** The icon of each result, before its word (#1679, point 5). */
const RESULT_ICON: Record<keyof typeof RESULT_LABEL, IconName> = {
  passed: "circle-check",
  not_exposed: "shield-check",
  failed: "circle-x",
  pending: "clock",
  inconclusive: "circle-question-mark",
};

/**
 * The DS emblems of the modules a validation can come from; every other provider draws
 * its Integrations catalog logo, the generic integration glyph when it has none (#4603).
 */
const PROVIDER_ICON = { openaev: "custom/openaev", opencti: "custom/opencti" } as const;

/** The mark before a validation provider's name: the module emblem, else the catalog logo. */
function ValidationProviderMark({ provider }: { provider: string }) {
  const key = validationProviderKey(provider);
  if (key && key in PROVIDER_ICON) return <CaseIcon name={PROVIDER_ICON[key as keyof typeof PROVIDER_ICON]} />;
  return <ProviderLogo provider={key ?? provider} decorative className="h-4 w-4 shrink-0" />;
}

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
}: {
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
  const rows = latestValidations(validations);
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
  if (useHideEmptySection(rows.length === 0 && !gate && !record && !scenario && !showNext, "openaev")) return null;

  return (
    <Card data-testid="ctem-case-validation">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.validation}>{t_i18n("Validation")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {scenario && (scenarioHref || missing !== null) && (
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="ctem-case-validation-scenario">
            {scenarioHref && (
              <Button variant="outline" size="sm" className="gap-1.5" asChild>
                <a href={scenarioHref} target="_blank" rel="noopener noreferrer" data-testid="ctem-case-scenario-link">
                  <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
                  {t_i18n("Open scenario")}
                </a>
              </Button>
            )}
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
        )}
        {/* The next check of a case under validation (#4802): the armed reminder, else the stall the sweep raised; nothing when neither. */}
        {showNext && (
          <div className="flex min-w-0" data-testid="ctem-case-validation-next">
            {nextCheck?.due_at ? (
              <CaseNextCheckLine c={{ state: "validating", next_check: nextCheck }} className="content-base" iconClassName="mt-0.5" wrap />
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
        {rows.length === 0 && !gate && !record && (
          <CaseSectionReason
            own={t_i18n("Checks in OpenAEV that prove whether the exposure is real, once the case is prioritized.")}
            source="openaev"
            icon={CASE_SECTION_ICON.validation}
            testId="ctem-case-validation-empty"
          />
        )}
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
              <span className="ml-auto whitespace-nowrap text-default-secondary">
                {intl.formatDate(gate.at, caseDateOptions(gate.at))}
              </span>
            )}
          </div>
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
        {rows.length > 0 && (
          <ul className="space-y-2" aria-label={t_i18n("Validation runs")}>
            {rows.map((v, index) => {
              const result = shownResult(v);
              const label = resultLabel({ ...v, result });
              // A detection or behaviour test that reported a pass on a patch or upgrade case (#1500, #2466).
              // Not one whose own platform settled nothing (#6849): reading a version would not answer it.
              const needsVersionRead = v.result === "inconclusive" && v.evidence_type === "validation" && v.run?.reported !== "inconclusive";
              const scopeLine = validationScopeLine(v, t_i18n, validationProgress(v));
              // A group the run names only by its raw id reads nothing: never a UUID on the page (#4805).
              const order = namedRunGroups(v.run_order);
              const exposure = isExposureProof(v);
              const overruled = v.before_reopening ? (v.before_reopening.devices?.length ? "some" : "whole") : null;
              return (
                <li key={`${v.ref}-${index}`} className="flex min-w-0 flex-col gap-1" data-testid="ctem-case-validation-run">
                  <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <span className="inline-flex items-center gap-1.5 font-medium" data-testid="ctem-case-validation-provider">
                      {v.provider === BY_PERSON ? <CaseIcon name="user" /> : <ValidationProviderMark provider={v.provider} />}
                      {v.provider === BY_PERSON ? t_i18n("Recorded by a person") : validationProviderName(v.provider)}
                    </span>
                    {exposure && (
                      <span className="text-default-secondary" data-testid="ctem-case-validation-kind">
                        {t_i18n("Initial exposure proof")}
                      </span>
                    )}
                    {label ? (
                      <ToneBadge
                        tone={overruled === "whole" ? "neutral" : RESULT_TONE[result as keyof typeof RESULT_LABEL]}
                        icon={<CaseIcon name={validationProgress(v) === "unconfirmed" ? "triangle-alert" : RESULT_ICON[result as keyof typeof RESULT_LABEL]} />}
                        data-testid="ctem-case-validation-result"
                      >
                        {t_i18n(label)}
                      </ToneBadge>
                    ) : (
                      <ToneBadge tone="neutral" icon={<CaseIcon name={RESULT_ICON.inconclusive} />} data-testid="ctem-case-validation-result">
                        {v.result}
                      </ToneBadge>
                    )}
                    {overruled && (
                      <span className="text-default-secondary" data-testid="ctem-case-validation-before-reopening">
                        {t_i18n("Before the reopening")}
                      </span>
                    )}
                    {v.at && (
                      <span className="ml-auto whitespace-nowrap text-default-secondary">
                        {intl.formatDate(v.at, caseDateOptions(v.at))}
                      </span>
                    )}
                  </span>
                  {scopeLine && (
                    <span className="inline-flex min-w-0 items-center gap-1.5" data-testid="ctem-case-validation-scope">
                      <CaseIcon name="server" />
                      <TruncatedText text={scopeLine} />
                    </span>
                  )}
                  {v.provider === BY_PERSON && v.ref && <PersonReference reference={v.ref} />}
                  {v.note && <ValidationNote note={v.note} />}
                  {overruled && (
                    <span className="text-default-secondary" data-testid="ctem-case-validation-reopened-hint">
                      {t_i18n(BEFORE_REOPENING_HINT[overruled])}
                    </span>
                  )}
                  {needsVersionRead && (
                    <span className="text-default-secondary" data-testid="ctem-case-validation-hint">
                      {v.provider === BY_PERSON
                        ? t_i18n("A passing test does not show that the fix is installed.")
                        : t_i18n("To make it conclusive, run a check that reads the running version on the asset: an authenticated scan or an agent.")}
                    </span>
                  )}
                  {order.length > 0 && (
                    <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                      <span className="inline-flex items-center gap-1.5 text-default-secondary">
                        <CaseIcon name={CASE_FACT_ICON.order} />
                        {t_i18n("Run order")}
                      </span>
                      <ol className="flex min-w-0 flex-wrap items-center gap-1.5" aria-label={t_i18n("Run order")} data-testid="ctem-case-validation-order">
                        {order.map((group, step) => (
                          <li key={`${group}-${step}`} className="min-w-0">
                            {/* A cut group name is named whole by the shared tooltip, keyboard included (UX round 1 on #1708, B4). */}
                            <ToneBadge tone="neutral" className="max-w-full">
                              <TruncatedText text={t_i18n("{step}. {group}", { step: step + 1, group })} />
                            </ToneBadge>
                          </li>
                        ))}
                      </ol>
                    </span>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
