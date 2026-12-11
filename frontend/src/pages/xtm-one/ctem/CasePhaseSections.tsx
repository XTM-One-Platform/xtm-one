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
import type { ReactNode } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseScopingRecord, CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { ACCEPT_RISK_GATE, CLOSE_WITHOUT_RETEST_GATE, GATE_LABEL, GATE_SHORT_LABEL, SCOPING_GATE } from "./case-gates";
import { EVIDENCE_REQUEST_STATUS_LABEL, evidenceRequestStep } from "./case-events";
import { CASE_SECTION_ICON, CaseCardTitleText, CaseIcon } from "./case-icons";
import { useHideEmptySection } from "./CaseSectionReason";
import { CaseWaitingGates, isClosureDecision, isScopingDecision, waitingGateRecords } from "./CaseWaitingGates";
import { GateDecisionRecord, caseDateOptions, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";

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
  const key = (name ?? "").trim().toLowerCase().replace(/\s+/g, " ").replace(/^primary asset$/, "primary assets");
  return key in SCOPING_FACTOR_LABEL ? SCOPING_FACTOR_LABEL[key as keyof typeof SCOPING_FACTOR_LABEL] : null;
}

/** The catalog label of a profile field key ("sector", "primary_assets", "regions"), else null. */
function scopingContextLabel(name: string | null | undefined): string | null {
  const key = labelKey(name ?? "");
  const field = key in SCOPING_CONTEXT_LABEL ? (key as keyof typeof SCOPING_CONTEXT_LABEL) : SCOPING_CONTEXT_ALIAS[key];
  return field ? SCOPING_CONTEXT_LABEL[field] : null;
}

/** One row of a scoping list (#4954 UX B2): name, figure, basis, aligned across the rows of the group. */
const SCOPING_ROW = "grid grid-cols-[minmax(0,10rem)_minmax(0,7rem)_minmax(0,1fr)] items-baseline gap-x-3";

/** A labelled group of the scoping record (#4954 UX B1), the group label as the case event dialog writes its own. */
function ScopingGroup({ label, testId, children }: { label: string; testId: string; children: ReactNode }) {
  return (
    <section className="flex min-w-0 flex-col gap-1" aria-label={label}>
      <h4 className="content-compact text-default-secondary">{label}</h4>
      <ul className="flex min-w-0 flex-col gap-1" data-testid={testId}>
        {children}
      </ul>
    </section>
  );
}

/**
 * The end-of-scoping record (#4954): the verdict, the relevance score against its bar, the factors,
 * the assets, the hunts and the context the verdict rests on, as the loop wrote them. A case scoped
 * before the record existed shows its verdict note alone, marked as read from a case note; the
 * analyst run the record names opens from the section (#4954 retest b, d).
 */
function ScopingRecord({ record }: { record: CtemCaseScopingRecord }) {
  const { t_i18n, intl } = useFormatter();
  const { count } = useNumberFormat();
  const { pathname } = useLocation();
  const relevance = record.relevance;
  const runId = record.refs?.run_id ?? null;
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
  return (
    <div className="flex min-w-0 flex-col gap-3" data-testid="ctem-case-scoping-verdict" data-verdict={record.verdict} data-source={record.source}>
      <div className="flex min-w-0 flex-wrap items-baseline gap-x-2">
        <span className="font-medium">{t_i18n(SCOPING_VERDICT_LABEL[record.verdict] ?? "Unproven")}</span>
        <span className="ml-auto flex flex-col items-end text-default-secondary">
          <span className="whitespace-nowrap">{intl.formatDate(record.at, caseDateOptions(record.at))}</span>
          {record.source === "note" && (
            <span className="content-compact" data-testid="ctem-case-scoping-from-note">
              {t_i18n("Read from a case note")}
            </span>
          )}
        </span>
      </div>
      {relevance && relevance.score != null && (
        <div className="text-default-secondary" data-testid="ctem-case-scoping-relevance">
          {relevance.bar != null
            ? t_i18n("Relevance {score} against a bar of {bar}", { score: count(relevance.score), bar: count(relevance.bar) })
            : t_i18n("Relevance {score}", { score: count(relevance.score) })}
          {relevance.override && <span className="block">{t_i18n("Override: {reason}", { reason: relevance.override })}</span>}
        </div>
      )}
      {record.summary && <p className="min-w-0 whitespace-pre-line break-words" data-testid="ctem-case-scoping-summary">{record.summary}</p>}
      {record.factors.length > 0 && (
        <ScopingGroup label={t_i18n("Relevance factors")} testId="ctem-case-scoping-factors">
          {record.factors.map((factor, index) => (
            <li key={`${factor.name ?? ""}-${index}`} className={SCOPING_ROW} data-applicable={factor.applicable ?? undefined}>
              <span className="min-w-0 break-words font-medium">{factor.name ? words(factor.name, scopingFactorLabel(factor.name)) : t_i18n("Factor")}</span>
              <span className="min-w-0 break-words text-default-secondary">
                {factor.applicable === false ? t_i18n("Not applicable") : factor.score != null ? t_i18n("Score {score}", { score: count(factor.score) }) : null}
              </span>
              <span className="min-w-0 break-words text-default-secondary">{factor.basis}</span>
            </li>
          ))}
        </ScopingGroup>
      )}
      {record.assets.length > 0 && (
        <ScopingGroup label={t_i18n("Assets in scope")} testId="ctem-case-scoping-assets">
          {record.assets.map((asset, index) => (
            <li key={`${asset.name ?? ""}-${index}`} className={SCOPING_ROW}>
              <span className="min-w-0 break-words font-medium">{asset.name ?? t_i18n("Asset")}</span>
              <span className="min-w-0 break-words text-default-secondary">{asset.primary ? t_i18n("Primary asset") : null}</span>
              <span className="min-w-0 break-words text-default-secondary">{asset.basis}</span>
            </li>
          ))}
        </ScopingGroup>
      )}
      {record.hunts.length > 0 && (
        <ScopingGroup label={t_i18n("Hunts")} testId="ctem-case-scoping-hunts">
          {record.hunts.map((hunt, index) => (
            <li key={`${hunt.source ?? ""}-${index}`} className={SCOPING_ROW}>
              <span className="min-w-0 break-words font-medium">{hunt.source ?? t_i18n("Hunt")}</span>
              <span className="min-w-0 break-words text-default-secondary">{hunt.window}</span>
              <span className="min-w-0 break-words">
                {hunt.query_summary}
                {hunt.result && <span className="block text-default-secondary">{hunt.result}</span>}
              </span>
            </li>
          ))}
        </ScopingGroup>
      )}
      {context.length > 0 && (
        <div className="text-default-secondary" data-testid="ctem-case-scoping-context">
          {t_i18n("Context read: {fields}", { fields: intl.formatList(context, { type: "conjunction" }) })}
        </div>
      )}
      {record.earlier_count > 0 && (
        <div className="text-default-secondary" data-testid="ctem-case-scoping-earlier">
          {t_i18n("{count, plural, one {# earlier verdict in the history} other {# earlier verdicts in the history}}", { count: record.earlier_count })}
        </div>
      )}
      {runId && (
        <RouterLink
          to={`/operations/executions/${runId}`}
          state={{ backTo: pathname, backLabel: "Back to Case" }}
          className="inline-flex items-center gap-1.5 self-start font-medium text-accent hover:underline"
          data-testid="ctem-case-scoping-run-link"
        >
          <CaseIcon name="external-link" />
          {t_i18n("Open the run")}
        </RouterLink>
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
  if (useHideEmptySection(!scoping && decided.length === 0 && requests.length === 0 && waiting.length === 0)) return null;

  return (
    <Card data-testid="ctem-case-scoping">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.scoping}>{t_i18n("Scoping")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {scoping && <ScopingRecord record={scoping} />}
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
