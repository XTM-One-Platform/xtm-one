// SPDX-License-Identifier: Apache-2.0

/**
 * The two phase sections of the case page that hold the decisions no other
 * section owns (#2798, Sam 28 Nov 2026: every decision inside its phase, no
 * standalone "Waits for a decision" block):
 *
 * - Scoping: the close at scoping as not relevant (`ctem.scoping.not_relevant`),
 *   its record once decided, the evidence requests of the case (a fact scoping
 *   could not read, asked instead of a close) and every waiting decision of the
 *   scoping phase.
 * - Re-test and closure: the end-of-loop closes (`ctem.close_without_retest`,
 *   `ctem.accept_risk`), their records once decided, and every other waiting
 *   decision no section owns.
 *
 * Each is left out of the page while it holds nothing (#2786).
 */
import { useLayoutEffect, useRef, useState } from "react";
import type { IconName } from "@filigran/design-system";
import { BadgeFocusTrigger } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { ToneBadge, type HotTone } from "@/components/ui/tone-badge";
import { Tip } from "@/components/ui/tooltip";
import { pivotModuleOf } from "@/lib/module-pivot";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseScopingRecord, CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { ACCEPT_RISK_GATE, CLOSE_WITHOUT_RETEST_GATE, GATE_LABEL, GATE_SHORT_LABEL, SCOPING_GATE } from "./case-gates";
import { EVIDENCE_REQUEST_STATUS_LABEL, evidenceRequestStep } from "./case-events";
import { CASE_FACT_ICON, CASE_SECTION_ICON, CaseCardTitleText, CaseFactChip, CaseIcon } from "./case-icons";
import { CaseDetailsDisclosure } from "./CaseDetailsDisclosure";
import { CaseFoldToggle, useCaseFold } from "./case-fold";
import { validationProviderKey, validationProviderName } from "./validation-provider";
import { useHideEmptySection } from "./CaseSectionReason";
import { CaseWaitingGates, isClosureDecision, isScopingDecision, waitingGateRecords } from "./CaseWaitingGates";
import { CaseDetailField, GateDecisionRecord, caseDateOptions, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";

/** One evidence request of a case, its newest status (#2798). */
export interface EvidenceRequest {
  what: string;
  assets: string | null;
  status: string;
  at: string | null;
}

/**
 * The evidence requests of a case from its `evidence_request` events, oldest first:
 * one per `what`, its newest status (an `answered` event names the request it answers). A
 * request the platform closed with the case reads `closed`, its assets kept, never the
 * stored marker (#4352). The API serves the history newest first: the events are walked in
 * time order so the newest event of a request wins whatever order they come in.
 */
export function evidenceRequests(history: readonly CtemCaseEvent[] | undefined): EvidenceRequest[] {
  const byWhat = new Map<string, EvidenceRequest>();
  const time = (event: CtemCaseEvent) => Date.parse(event.at ?? "") || 0;
  const inTimeOrder = [...(history ?? [])].sort((a, b) => time(a) - time(b));
  for (const event of inTimeOrder) {
    if (event.kind !== "evidence_request") continue;
    const what = (event.reason ?? "").trim();
    if (!what) continue;
    const previous = byWhat.get(what);
    const closed = evidenceRequestStep(event) === "closed";
    byWhat.set(what, {
      what,
      assets: (closed ? null : event.evidence) ?? previous?.assets ?? null,
      status: closed ? "closed" : (event.to ?? "open"),
      at: event.at ?? null,
    });
  }
  return [...byWhat.values()];
}

/** The verdict words of a scoping record (#4954), as the case notes write them. */
const SCOPING_VERDICT_LABEL: Record<CtemCaseScopingRecord["verdict"], string> = {
  "proven affected": "Proven affected",
  "proven not affected": "Proven not affected",
  unproven: "Unproven",
};

/**
 * The six relevance factors in words (#4954 UX B3), keyed by the name the loop writes in lower case
 * (`ctem_case_loop._NOTE_FACTOR`); a factor outside the set stays as the analyst wrote it. @i18n-keys
 */
const SCOPING_FACTOR_LABEL = {
  sector: "Sector",
  region: "Region",
  software: "Software",
  "primary assets": "Primary assets",
  pir: "PIR",
  activity: "Activity",
} as const;

/** The organization profile fields a scoping record names, in words (#4954 UX B3), keyed by the contract field. @i18n-keys */
const SCOPING_CONTEXT_LABEL = {
  name: "Organization name",
  sector: "Sector",
  sub_sector: "Sub-sector",
  regions: "Regions",
  size: "Size",
  primary_assets: "Primary assets",
  software: "Software",
  pir_ids: "PIRs",
  risk_appetite: "Risk tolerance per scenario",
} as const;

/** The other spellings of a profile field the analysts write ("region", "pirs", "primary asset"). */
const SCOPING_CONTEXT_ALIAS: Record<string, keyof typeof SCOPING_CONTEXT_LABEL> = {
  region: "regions",
  pir: "pir_ids",
  pirs: "pir_ids",
  primary_asset: "primary_assets",
  subsector: "sub_sector",
};

function labelKey(name: string): string {
  return name.trim().toLowerCase().replace(/[\s-]+/g, "_");
}

/** The catalog label of a factor name of the closed set, else null (the name stays as written). */
function scopingFactorLabel(name: string | null | undefined): string | null {
  const key = factorKey(name);
  return key ? SCOPING_FACTOR_LABEL[key] : null;
}

/** The catalog label of a profile field key ("sector", "primary_assets", "regions"), else null. */
function scopingContextLabel(name: string | null | undefined): string | null {
  const key = labelKey(name ?? "");
  const field = key in SCOPING_CONTEXT_LABEL ? (key as keyof typeof SCOPING_CONTEXT_LABEL) : SCOPING_CONTEXT_ALIAS[key];
  return field ? SCOPING_CONTEXT_LABEL[field] : null;
}

/** The verdict chip of a scoping record (#5128): the gate record grammar, tone and icon by what the verdict proves. */
const SCOPING_VERDICT_CHIP: Record<CtemCaseScopingRecord["verdict"], { tone: HotTone; icon: IconName }> = {
  "proven affected": { tone: "red", icon: "circle-alert" },
  "proven not affected": { tone: "green", icon: "circle-check" },
  unproven: { tone: "yellow", icon: "circle-question-mark" },
};

/** The icon of each relevance factor of the closed set (#5128), keyed as SCOPING_FACTOR_LABEL; design-system names only. */
const SCOPING_FACTOR_ICON: Record<keyof typeof SCOPING_FACTOR_LABEL, IconName> = {
  sector: "building-2",
  region: "earth",
  software: "monitor",
  "primary assets": "server",
  pir: "custom/target",
  activity: "activity",
};

/** The icon of each fact of the scoping Details (#5132 UX r1 B1), drawn by the shared CaseDetailField row. */
const SCOPING_DETAIL_ICON = {
  summary: CASE_FACT_ICON.comment,
  override: "thermometer",
  evidence: "search",
  context: CASE_FACT_ICON.meaning,
  earlier: CASE_SECTION_ICON.history,
} as const satisfies Record<string, IconName>;

/** Hunts a scoping record shows before the shared fold (#5128). */
const HUNTS_SHOWN = 3;

function factorKey(name: string | null | undefined): keyof typeof SCOPING_FACTOR_LABEL | null {
  const key = (name ?? "").trim().toLowerCase().replace(/\s+/g, " ").replace(/^primary asset$/, "primary assets");
  return key in SCOPING_FACTOR_LABEL ? (key as keyof typeof SCOPING_FACTOR_LABEL) : null;
}

/** The words of a text, lower case, letters and digits only. */
function wordsOf(text: string | null | undefined): string[] {
  return (text ?? "").toLowerCase().split(/[^\p{L}\p{N}]+/u).filter((word) => word.length > 1);
}

/**
 * Whether a scoping summary says something the lines above it do not (#5128): it is hidden when at least
 * 80% of its words are already in the hunt results or the relevance figures it would restate.
 */
export function scopingSummaryAddsValue(summary: string | null | undefined, said: readonly (string | null | undefined)[]): boolean {
  const words = wordsOf(summary);
  if (words.length === 0) return false;
  const known = new Set(said.flatMap((text) => wordsOf(text)));
  if (known.size === 0) return true;
  const repeated = words.filter((word) => known.has(word)).length;
  return repeated / words.length < 0.8;
}

/** The applicable factors of a scoping record (#5128): a not-applicable factor is not drawn. */
function applicableFactors(record: CtemCaseScopingRecord): CtemCaseScopingRecord["factors"] {
  return record.factors.filter((factor) => factor.applicable !== false && factor.name);
}

/**
 * Whether a scoping record says more than its verdict (Sam, 12 Dec 2026, #5132): a relevance score, a factor,
 * a hunt or a summary that adds to the verdict. A record with the verdict alone draws nothing, so the Scoping card is not drawn for it.
 */
export function scopingRecordHasContent(record: CtemCaseScopingRecord | null | undefined): boolean {
  if (!record) return false;
  if (record.relevance?.score != null) return true;
  if (applicableFactors(record).length > 0 || record.hunts.length > 0) return true;
  // A summary that restates the verdict says nothing more.
  return scopingSummaryAddsValue(record.summary, [record.verdict]);
}

/** The mark of a hunt source (#5128): the module emblem of OpenCTI, OpenAEV and OpenCRQ, else the catalog logo. */
function HuntSourceMark({ source }: { source: string }) {
  const key = validationProviderKey(source);
  const module = pivotModuleOf(key ?? source);
  if (module) return <CaseIcon name={`custom/${module}` as IconName} />;
  return <ProviderLogo provider={key ?? source} decorative className="h-4 w-4 shrink-0" />;
}

/** One hunt of a scoping record as one line (#5128): its source chip, its result in one sentence; window and query in the tip. */
function HuntLine({ hunt }: { hunt: CtemCaseScopingRecord["hunts"][number] }) {
  const { t_i18n } = useFormatter();
  const source = hunt.source ? validationProviderName(hunt.source) || hunt.source : t_i18n("Hunt");
  const tip = [hunt.query_summary, hunt.window].filter(Boolean).join(" · ");
  const chip = (
    <ToneBadge tone="neutral" icon={hunt.source ? <HuntSourceMark source={hunt.source} /> : <CaseIcon name="search" />} className="max-w-full">
      <span className="min-w-0 truncate">{source}</span>
    </ToneBadge>
  );
  return (
    <li className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1" data-testid="ctem-case-scoping-hunt">
      {tip ? (
        <Tip content={tip} side="top">
          <BadgeFocusTrigger aria-label={`${source}. ${tip}`} className="max-w-full">
            {chip}
          </BadgeFocusTrigger>
        </Tip>
      ) : (
        chip
      )}
      {hunt.result && <span className="min-w-0 break-words">{hunt.result}</span>}
    </li>
  );
}

/**
 * The end-of-scoping record (#4954, compact since #5128): what the section exists for, is this case ours and is
 * it proven, on what evidence. One decision line (the verdict chip, the relevance chip, the date), the relevance
 * factors as one row of chips, one line per hunt; a summary only when it says more than the hunts. What the page
 * already shows (the assets) is not repeated; the full summary, the hunt queries, the context read and the earlier
 * verdicts sit behind "Details", closed by default. No run link (#5128).
 */
function ScopingRecord({ record }: { record: CtemCaseScopingRecord }) {
  const { t_i18n, intl } = useFormatter();
  const { count } = useNumberFormat();
  const relevance = record.relevance;
  const verdict = SCOPING_VERDICT_CHIP[record.verdict] ?? SCOPING_VERDICT_CHIP.unproven;
  const hunts = useCaseFold(record.hunts, HUNTS_SHOWN);
  const words = (name: string | null | undefined, label: string | null) => (label ? t_i18n(label) : (name ?? ""));
  const context = record.context_fields
    .map((entry) => {
      if (typeof entry === "string") return words(entry, scopingContextLabel(entry));
      const field = words(entry.name, scopingContextLabel(entry.name));
      // One catalog phrase per field and its value (#4954 UX r2 B1): the colon follows the locale (fr "Secteur : X").
      if (field && entry.value) return t_i18n("{label}: {value}", { label: field, value: entry.value });
      return field || (entry.value ?? "");
    })
    .filter(Boolean);
  const relevanceText =
    relevance && relevance.score != null
      ? relevance.bar != null
        ? t_i18n("Relevance {score} / {bar}", { score: count(relevance.score), bar: count(relevance.bar) })
        : t_i18n("Relevance {score}", { score: count(relevance.score) })
      : null;
  // A not-applicable factor is not drawn (#5128): the chips say why the case is relevant.
  const factors = applicableFactors(record);
  const summaryShown =
    !!record.summary &&
    scopingSummaryAddsValue(record.summary, [
      ...record.hunts.map((hunt) => hunt.result),
      relevanceText,
      relevance ? `relevant ${relevance.score ?? ""} against a bar of ${relevance.bar ?? ""}` : null,
    ]);
  // The visible summary is repeated in Details only when its two lines clip it (#5132 UX r1 B2).
  const summaryRef = useRef<HTMLParagraphElement>(null);
  const [summaryClamped, setSummaryClamped] = useState(false);
  useLayoutEffect(() => {
    const node = summaryRef.current;
    setSummaryClamped(!!node && node.scrollHeight > node.clientHeight);
  }, [summaryShown, record.summary]);
  const huntDetails = record.hunts.filter((hunt) => hunt.query_summary || hunt.window);
  const hasDetails =
    !!record.summary || huntDetails.length > 0 || context.length > 0 || record.earlier.length > 0 || !!relevance?.override;

  return (
    <div className="flex min-w-0 flex-col gap-1.5" data-testid="ctem-case-scoping-verdict" data-verdict={record.verdict} data-source={record.source}>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1" data-testid="ctem-case-scoping-line">
        <ToneBadge tone={verdict.tone} icon={<CaseIcon name={verdict.icon} />} data-testid="ctem-case-scoping-verdict-chip" data-icon={verdict.icon}>
          {t_i18n(SCOPING_VERDICT_LABEL[record.verdict] ?? "Unproven")}
        </ToneBadge>
        {relevanceText && (
          <CaseFactChip icon="thermometer" tone={relevance?.relevant ? "green" : "neutral"} testId="ctem-case-scoping-relevance">
            {relevanceText}
          </CaseFactChip>
        )}
        {record.source === "note" && (
          <CaseFactChip icon="sticky-note" testId="ctem-case-scoping-from-note">
            {t_i18n("Read from a case note")}
          </CaseFactChip>
        )}
        <span className="ml-auto whitespace-nowrap text-default-secondary" data-testid="ctem-case-scoping-at">
          {intl.formatDate(record.at, caseDateOptions(record.at))}
        </span>
      </div>
      {factors.length > 0 && (
        <div className="flex min-w-0 flex-wrap items-center gap-1.5" data-testid="ctem-case-scoping-factors">
          {factors.map((factor, index) => {
            const key = factorKey(factor.name);
            const label = words(factor.name, scopingFactorLabel(factor.name));
            const text = factor.score != null ? t_i18n("{label}: {value}", { label, value: count(factor.score) }) : label;
            return (
              <CaseFactChip
                key={`${factor.name ?? ""}-${index}`}
                icon={key ? SCOPING_FACTOR_ICON[key] : "circle"}
                tip={factor.basis ?? undefined}
                testId="ctem-case-scoping-factor"
              >
                {text}
              </CaseFactChip>
            );
          })}
        </div>
      )}
      {record.hunts.length > 0 && (
        <>
          <ul id="ctem-case-scoping-hunts" className="flex min-w-0 flex-col gap-1" aria-label={t_i18n("Evidence")} data-testid="ctem-case-scoping-hunts">
            {hunts.visible.map((hunt, index) => (
              <HuntLine key={`${hunt.source ?? ""}-${index}`} hunt={hunt} />
            ))}
          </ul>
          <CaseFoldToggle fold={hunts} controls="ctem-case-scoping-hunts" testId="ctem-case-scoping-hunts-more" />
        </>
      )}
      {summaryShown && (
        <p ref={summaryRef} className="min-w-0 line-clamp-2 break-words" data-testid="ctem-case-scoping-summary">
          {record.summary}
        </p>
      )}
      {hasDetails && (
        <CaseDetailsDisclosure toggleTestId="ctem-case-scoping-details-toggle" panelTestId="ctem-case-scoping-details">
          <dl className="flex min-w-0 flex-col gap-1">
            {record.summary && (!summaryShown || summaryClamped) && (
              <CaseDetailField label={t_i18n("Summary")} icon={SCOPING_DETAIL_ICON.summary} testId="ctem-case-scoping-details-summary">
                <span className="min-w-0 whitespace-pre-line break-words">{record.summary}</span>
              </CaseDetailField>
            )}
            {relevance?.override && (
              <CaseDetailField label={t_i18n("Relevance override")} icon={SCOPING_DETAIL_ICON.override} testId="ctem-case-scoping-override">
                {relevance.override}
              </CaseDetailField>
            )}
            {huntDetails.length > 0 && (
              <CaseDetailField label={t_i18n("Evidence")} icon={SCOPING_DETAIL_ICON.evidence} testId="ctem-case-scoping-details-hunts">
                <ul className="flex min-w-0 flex-col gap-0.5">
                  {huntDetails.map((hunt, index) => (
                    <li key={`${hunt.source ?? ""}-${index}`} className="min-w-0 break-words">
                      {[hunt.source ? validationProviderName(hunt.source) || hunt.source : null, hunt.query_summary, hunt.window].filter(Boolean).join(" · ")}
                    </li>
                  ))}
                </ul>
              </CaseDetailField>
            )}
            {context.length > 0 && (
              <CaseDetailField label={t_i18n("Context read")} icon={SCOPING_DETAIL_ICON.context} testId="ctem-case-scoping-context">
                {intl.formatList(context, { type: "conjunction" })}
              </CaseDetailField>
            )}
            {record.earlier.length > 0 && (
              <CaseDetailField label={t_i18n("Earlier verdicts")} icon={SCOPING_DETAIL_ICON.earlier} testId="ctem-case-scoping-earlier">
                <ul className="flex min-w-0 flex-col gap-0.5">
                  {record.earlier.map((earlier, index) => (
                    <li key={`${earlier.at}-${index}`} className="flex min-w-0 flex-wrap items-baseline gap-x-2">
                      <span className="font-medium">
                        {earlier.verdict && earlier.verdict in SCOPING_VERDICT_LABEL
                          ? t_i18n(SCOPING_VERDICT_LABEL[earlier.verdict as CtemCaseScopingRecord["verdict"]])
                          : (earlier.verdict ?? t_i18n("Unproven"))}
                      </span>
                      <span className="whitespace-nowrap text-default-secondary">{intl.formatDate(earlier.at, caseDateOptions(earlier.at))}</span>
                      {earlier.summary && <span className="min-w-0 break-words text-default-secondary">{earlier.summary}</span>}
                    </li>
                  ))}
                </ul>
              </CaseDetailField>
            )}
          </dl>
        </CaseDetailsDisclosure>
      )}
    </div>
  );
}

interface PhaseSectionProps {
  state: CtemCaseState | null | undefined;
  gates?: readonly CtemCaseGateRecord[];
  otherDecisions?: readonly CtemCaseGateRecord[];
  history: readonly CtemCaseEvent[];
  personName?: (id: string) => string | null;
  /** Scoping only: the case's end-of-scoping record (#4954). */
  scoping?: CtemCaseScopingRecord | null;
}

/** The decided records of *keys*, in that order: a waiting record is drawn by the waiting block. */
function decidedRecords(gates: readonly CtemCaseGateRecord[] | undefined, keys: readonly string[]): CtemCaseGateRecord[] {
  return keys
    .map((key) => gateRecordOf(gates, key))
    .filter((record): record is CtemCaseGateRecord => !!record && record.status !== "waiting");
}

export function CaseScoping({ state, gates, otherDecisions, history, personName, scoping }: PhaseSectionProps) {
  const { t_i18n, intl } = useFormatter();
  const decided = decidedRecords(gates, [SCOPING_GATE]);
  const requests = evidenceRequests(history);
  const waiting = waitingGateRecords(state, gates, otherDecisions).filter(isScopingDecision);
  // A verdict-only record is not drawn (Sam, 12 Dec 2026, #5132): the card exists only when it says more.
  const shown = scopingRecordHasContent(scoping) ? scoping : null;
  if (useHideEmptySection(!shown && decided.length === 0 && requests.length === 0 && waiting.length === 0)) return null;

  return (
    <Card data-testid="ctem-case-scoping">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.scoping}>{t_i18n("Scoping")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {shown && <ScopingRecord record={shown} />}
        {decided.map((record) => (
          <GateDecisionRecord
            key={record.key}
            record={record}
            // One gate: the card names the phase, the record its outcome (#4805). Closure holds two: each is named.
            byLabel={gateAnswererName(record, history, personName)}
            testId="ctem-case-scoping-record"
          />
        ))}
        {requests.length > 0 && (
          <ul className="space-y-1" aria-label={t_i18n("Evidence requests")} data-testid="ctem-case-evidence-requests">
            {requests.map((request) => (
              <li
                key={request.what}
                className="flex flex-wrap items-baseline gap-x-2"
                data-testid="ctem-case-evidence-request"
                data-status={request.status}
              >
                <span className="font-medium">{t_i18n(EVIDENCE_REQUEST_STATUS_LABEL[request.status] ?? "Evidence requested")}</span>
                <span>{request.what}</span>
                {request.assets && <span className="text-default-secondary">{t_i18n("On {assets}", { assets: request.assets })}</span>}
                {request.at && (
                  <span className="ml-auto whitespace-nowrap text-default-secondary">
                    {intl.formatDate(request.at, caseDateOptions(request.at))}
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}
        <CaseWaitingGates
          state={state}
          gates={gates}
          otherDecisions={otherDecisions}
          history={history}
          personName={personName}
          include={isScopingDecision}
        />
      </CardContent>
    </Card>
  );
}

export function CaseClosure({ state, gates, otherDecisions, history, personName }: PhaseSectionProps) {
  const { t_i18n } = useFormatter();
  const decided = decidedRecords(gates, [CLOSE_WITHOUT_RETEST_GATE, ACCEPT_RISK_GATE]);
  const waiting = waitingGateRecords(state, gates, otherDecisions).filter(isClosureDecision);
  if (useHideEmptySection(decided.length === 0 && waiting.length === 0)) return null;

  return (
    <Card data-testid="ctem-case-closure">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.closure}>{t_i18n("Re-test and closure")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {decided.map((record) => (
          <GateDecisionRecord
            key={record.key}
            record={record}
            // By its short name, as Mobilization titles its gates (UX round 1 on #4838, B1).
            title={t_i18n(GATE_SHORT_LABEL[record.key] ?? GATE_LABEL[record.key] ?? "Gate")}
            byLabel={gateAnswererName(record, history, personName)}
            testId="ctem-case-closure-record"
          />
        ))}
        <CaseWaitingGates
          state={state}
          gates={gates}
          otherDecisions={otherDecisions}
          history={history}
          personName={personName}
          include={isClosureDecision}
        />
      </CardContent>
    </Card>
  );
}
