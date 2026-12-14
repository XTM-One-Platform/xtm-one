// SPDX-License-Identifier: Apache-2.0

/**
 * The Decisions card of the case page: the decisions no other section owns
 * (#2798, Sam 28 Nov 2026: every decision inside the page, no standalone
 * "Waits for a decision" block), in one card since #5128 (Sam, 12 Dec 2026:
 * no Scoping card, the case notes stay the log, the header says the why):
 *
 * - the close at scoping as not relevant (`ctem.scoping.not_relevant`) once
 *   decided, and the evidence requests of the case (a fact scoping could not
 *   read, asked instead of a close);
 * - the end-of-loop closes (`ctem.close_without_retest`, `ctem.accept_risk`)
 *   once decided;
 * - every waiting decision no other section owns.
 *
 * The card is left out of the page while it holds nothing (#2786).
 */
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useFormatter } from "@/i18n";
import { ACCEPT_RISK_GATE, CLOSE_WITHOUT_RETEST_GATE, GATE_LABEL, GATE_SHORT_LABEL, SCOPING_GATE } from "./case-gates";
import { EVIDENCE_REQUEST_STATUS_LABEL, evidenceRequestStep } from "./case-events";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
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

/** Whether a waiting record is drawn by the Decisions card: a scoping-phase or an end-of-loop decision. */
export function isCaseDecision(record: Pick<CtemCaseGateRecord, "key" | "phase">): boolean {
  return isScopingDecision(record) || isClosureDecision(record);
}

interface DecisionsProps {
  state: CtemCaseState | null | undefined;
  gates?: readonly CtemCaseGateRecord[];
  otherDecisions?: readonly CtemCaseGateRecord[];
  history: readonly CtemCaseEvent[];
  personName?: (id: string) => string | null;
}

/** The decided records of *keys*, in that order: a waiting record is drawn by the waiting block. */
function decidedRecords(gates: readonly CtemCaseGateRecord[] | undefined, keys: readonly string[]): CtemCaseGateRecord[] {
  return keys
    .map((key) => gateRecordOf(gates, key))
    .filter((record): record is CtemCaseGateRecord => !!record && record.status !== "waiting");
}

export function CaseDecisions({ state, gates, otherDecisions, history, personName }: DecisionsProps) {
  const { t_i18n, intl } = useFormatter();
  const decided = decidedRecords(gates, [SCOPING_GATE, CLOSE_WITHOUT_RETEST_GATE, ACCEPT_RISK_GATE]);
  const requests = evidenceRequests(history);
  const waiting = waitingGateRecords(state, gates, otherDecisions).filter(isCaseDecision);
  if (useHideEmptySection(decided.length === 0 && requests.length === 0 && waiting.length === 0)) return null;

  return (
    <Card data-testid="ctem-case-decisions">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.decisions}>{t_i18n("Decisions")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {decided.map((record) => (
          <GateDecisionRecord
            key={record.key}
            record={record}
            // By its short name: the card holds several gates (UX round 1 on #4838, B1).
            title={t_i18n(GATE_SHORT_LABEL[record.key] ?? GATE_LABEL[record.key] ?? "Gate")}
            byLabel={gateAnswererName(record, history, personName)}
            testId="ctem-case-decision-record"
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
          include={isCaseDecision}
        />
      </CardContent>
    </Card>
  );
}
