// SPDX-License-Identifier: Apache-2.0

/**
 * The decisions a case waits on, inside the phase section they belong to (#2798,
 * Sam 28 Nov 2026: no standalone "Waits for a decision" block on the page; the
 * Decisions card mounts it with `include`, #5128), one line per
 * waiting gate record, "Waits for <recipient>: <gate>" (#2464). The decision is
 * answered on the page: no link away while its card renders in place (here or
 * in its section); "Open the decision", a DS button, only when the viewer
 * cannot read the item on the page, opened over the case page (#3021). Read from the case's resolved records
 * (`gates`) alone, never from who works the case, so a running, failed or
 * unknown worker never hides a waiting decision. A gate no section of the page
 * owns (`ctem.accept_risk`, `ctem.close_without_retest`, any gate added later)
 * gets its decision card here; a gate a section owns is answered in it. A
 * decision keyed outside the gate catalog (`other_decisions`, #2782, e.g.
 * `ctem:evidence:<case>`) is named by its title and answered here too. A gate
 * whose answer the platform holds (#6580) waits for nobody: its line reads
 * "Decision recorded", and so does the title once no other gate waits.
 */
import { useRef } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { holdsAnswer } from "@/components/decisions/held-answer";
import { Button } from "@/components/ui/button";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { workItemPath } from "@/lib/task-routes";
import { GATE_LABEL, REMEDIATION_GATE, SCOPING_GATE } from "./case-gates";
import { CASE_FACT_ICON, CaseCardTitleText } from "./case-icons";
import { CaseGateDecision, useGateAnswerState, useGateDecisionItem } from "./CaseGateDecision";
import { useOpenCaseDecision } from "./CaseDecisionDialog";
import { CollapseFrame, useCollapseOut } from "./GateApplyingNotice";
import { useGatesAnsweredPhase } from "./gate-applying";
import { MOBILIZATION_GATES } from "./case-mobilization";
import { REVIEW_GATE } from "./case-review";
import { VALIDATION_GATE } from "./case-validation";

/** The gates a section of the case page answers in place. */
const SECTION_GATES: ReadonlySet<string> = new Set([REVIEW_GATE, VALIDATION_GATE, REMEDIATION_GATE, ...MOBILIZATION_GATES]);

/** Whether a waiting record belongs to the Scoping section (#2798): the scoping gate, a scoping-phase gate no other section owns, an evidence decision. */
export function isScopingDecision(record: Pick<CtemCaseGateRecord, "key" | "phase">): boolean {
  if (SECTION_GATES.has(record.key)) return false;
  return (
    record.key === SCOPING_GATE ||
    record.phase === "prioritization" ||
    record.phase === "discovery" ||
    record.key.startsWith("ctem:evidence")
  );
}

/** Whether a waiting record is an end-of-loop decision of the Decisions card (#2798, #5128): every gate no section owns that is not of scoping. */
export function isClosureDecision(record: Pick<CtemCaseGateRecord, "key" | "phase">): boolean {
  return !SECTION_GATES.has(record.key) && !isScopingDecision(record);
}

/** Who a decision was asked of when the viewer may not see the name. @i18n-keys */
const RECIPIENT_FALLBACK = {
  user: "a person",
  group: "a group",
  company: "everyone in the company",
  admins: "the administrators",
} as const;

/** The waiting records of a case, oldest asked first; none unless the case waits for a decision or a record waits. */
export function waitingGateRecords(
  state: CtemCaseState | null | undefined,
  gates: readonly CtemCaseGateRecord[] | undefined,
  others: readonly CtemCaseGateRecord[] | undefined = undefined,
): CtemCaseGateRecord[] {
  if (state === "resolved" || state === "accepted_risk") return [];
  // A catalog gate's item is never listed twice (#2782): the backend keeps it out of `others`, the page checks too.
  const items = new Set((gates ?? []).map((g) => g.work_item_id).filter(Boolean));
  return [...(gates ?? []), ...(others ?? []).filter((o) => !o.work_item_id || !items.has(o.work_item_id))]
    .filter((g) => g.status === "waiting")
    .slice()
    .sort((a, b) => (a.asked_at ?? "").localeCompare(b.asked_at ?? ""));
}

/** One waiting line; its link away only when the decision card cannot render on the page. */
function WaitingGateLine({ record, recipient }: { record: CtemCaseGateRecord; recipient: string }) {
  const { t_i18n } = useFormatter();
  const openDecision = useOpenCaseDecision();
  // The same read as the card's own (CaseGateDecision, the sections): found, the card is on the page.
  const { item, isLoading } = useGateDecisionItem(record, true);
  // Answered and being applied (#2746): no link to a decision that is no longer open.
  const answer = useGateAnswerState(record, record.status === "waiting");
  const linkAway = !!record.work_item_id && !item && !isLoading && !answer;
  const gate = record.title || t_i18n(GATE_LABEL[record.key] ?? "Gate");
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1" data-testid="ctem-case-waiting-gate" data-gate={record.key}>
      <span>
        {answer || holdsAnswer(item)
          ? t_i18n("Decision recorded: {gate}", { gate })
          : t_i18n("Waits for {name}: {gate}", { name: recipient, gate })}
      </span>
      {linkAway && openDecision && (
        // On the case page it opens over the case (#3021), never on the Work items screen.
        <Button
          variant="outline"
          size="sm"
          className="gap-1.5"
          onClick={() => openDecision(record.work_item_id!)}
          data-testid="ctem-case-waiting-gate-open"
        >
          <Icon name="maximize-2" size={16} aria-hidden />
          {t_i18n("Open the decision")}
        </Button>
      )}
      {linkAway && !openDecision && (
        <Button variant="outline" size="sm" className="gap-1.5" asChild>
          <RouterLink to={workItemPath(record.work_item_id!)} data-testid="ctem-case-waiting-gate-open">
            <Icon name="external-link" size={16} />
            {t_i18n("Open the decision")}
          </RouterLink>
        </Button>
      )}
    </li>
  );
}

export function CaseWaitingGates({
  state,
  gates,
  otherDecisions,
  history,
  personName,
  include,
}: {
  state: CtemCaseState | null | undefined;
  gates?: readonly CtemCaseGateRecord[];
  /** The open decisions keyed outside the gate catalog (#2782), answered on this card. */
  otherDecisions?: readonly CtemCaseGateRecord[];
  history: readonly CtemCaseEvent[];
  personName?: (id: string) => string | null;
  /** The records of the phase section that mounts it (#2798); every waiting record when absent. */
  include?: (record: CtemCaseGateRecord) => boolean;
}) {
  const { t_i18n } = useFormatter();
  const live = waitingGateRecords(state, gates, otherDecisions).filter((record) => !include || include(record));
  // The last waiting records stay for the collapse once the loop applied them (#2746): the card folds away, never jumps.
  const kept = useRef<CtemCaseGateRecord[]>(live);
  if (live.length > 0) kept.current = live;
  const frame = useCollapseOut(live.length > 0);
  // Every gate of the card answered (#2757 UX round 1, B2): it no longer waits, the loop is applying it,
  // or the run applying one of them failed (UX round 3, B1): the title reads the gates' phases, never answered alone.
  const answeredPhase = useGatesAnsweredPhase((live.length > 0 ? live : kept.current).map((record) => record.work_item_id));
  if (!frame.render) return null;
  const waiting = live.length > 0 ? live : kept.current;
  if (waiting.length === 0) return null;
  // Set apart from the lines above, so a decision card never reads as one more line (#2477 UX round 1).
  const inline = waiting.filter((record) => !SECTION_GATES.has(record.key));
  const recipient = (record: CtemCaseGateRecord) =>
    record.asked_of?.name ||
    t_i18n(RECIPIENT_FALLBACK[(record.asked_of?.type ?? "user") as keyof typeof RECIPIENT_FALLBACK] ?? RECIPIENT_FALLBACK.user);

  return (
    <CollapseFrame closing={frame.closing} testId="ctem-case-waiting-gates-frame">
    <div className="space-y-3 content-base" data-testid="ctem-case-waiting-gates">
        <p className="font-medium">
          {answeredPhase === "failed" ? (
            <CaseCardTitleText icon="circle-alert">{t_i18n("Decision not applied")}</CaseCardTitleText>
          ) : answeredPhase === "held" ? (
            <CaseCardTitleText icon="triangle-alert">{t_i18n("Answer recorded, not applied yet")}</CaseCardTitleText>
          ) : answeredPhase === "applying" ? (
            <CaseCardTitleText icon="loader-circle">{t_i18n("Decision being applied")}</CaseCardTitleText>
          ) : (
            <CaseCardTitleText icon={CASE_FACT_ICON.wait}>{t_i18n("Waits for a decision")}</CaseCardTitleText>
          )}
        </p>
        <ul className="space-y-1">
          {waiting.map((record) => (
            <WaitingGateLine key={record.key} record={record} recipient={recipient(record)} />
          ))}
        </ul>
        {inline.length > 0 && (
          <div className="flex flex-col gap-4 border-t border-elevation-subtle-soft pt-4" data-testid="ctem-case-waiting-gate-decisions">
            {inline.map((record) => (
              <CaseGateDecision
                key={record.key}
                record={record}
                history={history}
                personName={personName}
                titled
                testId="ctem-case-waiting-gate-decision"
              />
            ))}
          </div>
        )}
    </div>
    </CollapseFrame>
  );
}
