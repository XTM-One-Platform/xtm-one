// SPDX-License-Identifier: Apache-2.0

/**
 * The open decision cards of a case keyed outside `ctem:<x>:<case id>` (#5740): an execution fault, a PIR desk
 * card, a detection gap card, a rule's production change (`get_ctem_case.case_decisions`), shown in the
 * Remediation flow where they block the case, never in a generic list (Sam, 16 Dec 2026, on #5740).
 *
 * Several cards read as tabs, one per decision, with the step's count in the heading, so the person moves from one
 * to the next without leaving the case. A tab's label is cut to its width with the full title in a `Tip`, and a
 * waiting tab says so to a screen reader too (UX round 1 on #5834, B1). The tab keeps its own Tabs `data-state` under
 * the Tip, so the selected tab reads in brand colour (UX round 2 on #5834, B6).
 *
 * Each card is drawn as the gate step next to it draws its decision (UX round 1 on #5834, B3): the shared status
 * row of `GateDecisionRecord` (the Waiting or Being applied chip, the wait and deadline, the explanation), then,
 * while it waits, the unified decision card (`WorkItemDecisionCard`) answered in place. What the card asks is
 * written only when its item carries no question of its own. An answered card reads "Being applied", with who
 * answered and when (#7396), until its item is done or cancelled, when the backend stops listing it.
 * The artifacts of a decision (a drafted rule, an approved artefact) are #5742's: the tab leaves them to it.
 *
 * A PIR desk hunt draft card is a decision of its hunting case, drawn like the others (#5875). A PIR desk filing
 * card decides an OpenCTI filing outside cases: `CaseRelatedIntelligence` lists it apart, by title with an Open
 * card link, with no wait, deadline or answer.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Tip } from "@/components/ui/tooltip";
import { Icon, Tabs, TabsContent, TabsList, TabsTrigger } from "@filigran/design-system";
import { holdsAnswer } from "@/components/decisions/held-answer";
import { WorkItemDecisionCard } from "@/components/work-items/WorkItemDecisionCard";
import type { CtemCaseDecisionCard, CtemCaseGateRecord } from "@/hooks/api/useCtemCasesApi";
import { useWorkItem } from "@/hooks/api/useWorkItemApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import { workItemPath } from "@/lib/task-routes";
import { waitsForAnswer } from "@/lib/work-item-context";
import { useOpenCaseDecision } from "./CaseDecisionDialog";
import { GateDecisionAnchor } from "./CaseGateDecision";
import { GateDecisionRecord } from "./GateDecisionRecord";
import { caseDecisionAnchor } from "./case-workers";

/** What each family asks, when its card holds no question of its own. */
const FAMILY_ASKS: Record<string, string> = {
  execution_fault: "Whether the failed execution is fixed or accepted, before the case's next re-run",
  pir_desk: "Whether the hunt package for this threat goes to the live graph",
  detection_gap: "How to close the detection gap the case found",
  rule_change: "Whether the detection rule goes to production",
};

/**
 * A card as the decision record the gate steps draw (B3 of UX round 1 on #5834): waiting while it waits for a
 * person, else being applied, with who answered and when (#7396). Built from the case read alone, so the status row
 * never waits on the item read.
 */
function decisionCardRecord(card: CtemCaseDecisionCard, now: number = Date.now()): CtemCaseGateRecord {
  const asked = card.asked_at ? Date.parse(card.asked_at) : Number.NaN;
  return {
    key: card.key,
    title: card.title,
    phase: null,
    status: "waiting",
    asked_at: card.asked_at,
    asked_of: null,
    asked_by_agent: null,
    deadline: card.deadline,
    answered_at: card.waiting ? null : (card.answered_at ?? null),
    answered_by: card.waiting ? null : (card.answered_by ?? null),
    acted_by: card.waiting ? null : (card.acted_by ?? null),
    surface: null,
    option: null,
    comment: null,
    reason: null,
    passed_at: null,
    wait_seconds: card.waiting && Number.isFinite(asked) ? Math.max(0, (now - asked) / 1000) : null,
    decision_id: null,
    work_item_id: card.work_item_id,
    decision_filed: true,
    recorded_on_case: false,
    next: null,
  };
}

function DecisionCardPanel({ card }: { card: CtemCaseDecisionCard }) {
  const { t_i18n } = useFormatter();
  const { user, isAdmin } = useAuth();
  const navigate = useNavigate();
  const openDecision = useOpenCaseDecision();
  const read = useWorkItem(card.work_item_id);
  const item = read.data ?? null;
  const answerable = card.waiting && !!item && waitsForAnswer(item);
  // The question once: an item's own question titles its decision card, so the family line stands in only without it.
  const asks = item?.ask?.question ? null : t_i18n(FAMILY_ASKS[card.family] ?? "A decision on this case");
  const open = () => (openDecision ? openDecision(card.work_item_id) : navigate(workItemPath(card.work_item_id)));
  return (
    <div className="flex min-w-0 flex-col gap-3" data-testid="ctem-case-decision-card" data-family={card.family} data-waiting={card.waiting}>
      <GateDecisionRecord
        record={decisionCardRecord(card)}
        title={card.title || t_i18n("Decision")}
        applying={card.waiting ? null : "applying"}
        held={holdsAnswer(item)}
        testId="ctem-case-decision-card-record"
      />
      {asks && (
        <span className="text-default-secondary break-words" data-testid="ctem-case-decision-card-asks">
          {asks}
        </span>
      )}
      {answerable && item ? (
        <GateDecisionAnchor gate={caseDecisionAnchor(card.work_item_id)}>
          <WorkItemDecisionCard
            item={item}
            inCase
            canAnswer={mayAnswerCaseGate(item, user, Boolean(isAdmin))}
            readOnlyNote={t_i18n("Only an administrator or a member of a group whose role carries Decide on CTEM cases can answer this decision.")}
            onAnswered={() => void read.refetch()}
          />
        </GateDecisionAnchor>
      ) : (
        <span className="flex min-w-0">
          <Button variant="outline" size="sm" className="gap-1.5" onClick={open} data-testid="ctem-case-decision-card-open">
            <Icon name={openDecision ? "maximize-2" : "external-link"} size={16} aria-hidden />
            {t_i18n("Open card")}
          </Button>
        </span>
      )}
      {!card.waiting && (
        <span className="content-compact text-default-secondary" data-testid="ctem-case-decision-card-applying">
          {t_i18n("Decision recorded. The loop is applying it.")}
        </span>
      )}
    </div>
  );
}

/** The PIR desk filing cards linked to the case: related intelligence, outside cases (#5875 C). */
export function CaseRelatedIntelligence({ cards }: { cards: readonly CtemCaseDecisionCard[] | undefined }) {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const openDecision = useOpenCaseDecision();
  const list = cards ?? [];
  if (list.length === 0) return null;
  const open = (id: string) => (openDecision ? openDecision(id) : navigate(workItemPath(id)));
  return (
    <section className="mt-4 flex min-w-0 flex-col gap-2 border-t border-elevation-subtle-soft pt-4" aria-label={t_i18n("Related intelligence")} data-testid="ctem-case-related-intelligence">
      <span className="font-medium">{t_i18n("Related intelligence")}</span>
      <span className="text-default-secondary">{t_i18n("Intelligence drafts linked to this case. They are not decisions of the case.")}</span>
      <ul className="flex min-w-0 flex-col gap-2">
        {list.map((card) => (
          <li key={card.work_item_id} className="flex min-w-0 items-center gap-2" data-testid="ctem-case-related-intelligence-row">
            <span className="min-w-0 flex-1 break-words">{card.title || t_i18n("Intelligence draft")}</span>
            <Button variant="outline" size="sm" className="shrink-0 gap-1.5" onClick={() => open(card.work_item_id)} data-testid="ctem-case-related-intelligence-open">
              <Icon name={openDecision ? "maximize-2" : "external-link"} size={16} aria-hidden />
              {t_i18n("Open card")}
            </Button>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function CaseDecisionCards({ decisions }: { decisions: readonly CtemCaseDecisionCard[] | undefined }) {
  const { t_i18n } = useFormatter();
  const cards = decisions ?? [];
  const [active, setActive] = useState<string | null>(null);
  if (cards.length === 0) return null;
  const waiting = cards.filter((c) => c.waiting).length;
  // The step's own cards: the case's other cards sit in their own steps (B2 of UX round 1 on #5834).
  const heading = (
    <span className="text-default-secondary" data-testid="ctem-case-decision-cards-count">
      {t_i18n("{count, plural, one {# decision} other {# decisions}} in this step, {waiting, plural, =0 {none waiting for you} other {# waiting for you}}", {
        count: cards.length,
        waiting,
      })}
    </span>
  );
  if (cards.length === 1) {
    return (
      <div className="flex min-w-0 flex-col gap-2" data-testid="ctem-case-decision-cards">
        {heading}
        <DecisionCardPanel card={cards[0]} />
      </div>
    );
  }
  const value = active && cards.some((c) => c.work_item_id === active) ? active : (cards.find((c) => c.waiting) ?? cards[0]).work_item_id;
  return (
    <div className="flex min-w-0 flex-col gap-2" data-testid="ctem-case-decision-cards">
      {heading}
      <Tabs value={value} onValueChange={setActive} className="min-w-0">
        <TabsList className="max-w-full overflow-x-auto" aria-label={t_i18n("Decisions in this step")}>
          {cards.map((card, i) => {
            const label = card.title || t_i18n("Decision {n}", { n: i + 1 });
            // The Tip's trigger slot writes its own `data-state` (closed, delayed-open) on the tab, which would hide
            // the selected tab's style (UX round 2 on #5834, B6). A prop of the child wins over the slot's, so the tab
            // states its Tabs state itself and the Tip still opens on hover and focus of the whole tab.
            const selected = card.work_item_id === value;
            return (
              <Tip key={card.work_item_id} content={label}>
                <TabsTrigger
                  value={card.work_item_id}
                  data-state={selected ? "active" : "inactive"}
                  className="min-w-0 max-w-[220px]"
                  data-testid="ctem-case-decision-card-tab"
                >
                  <span className="min-w-0 truncate">{label}</span>
                  {card.waiting && (
                    <>
                      <span aria-hidden className="ml-1.5 size-2 shrink-0 rounded-full bg-feedback-warning-primary" />
                      <span className="sr-only" data-testid="ctem-case-decision-card-tab-waiting">
                        {t_i18n("Waiting for you")}
                      </span>
                    </>
                  )}
                </TabsTrigger>
              </Tip>
            );
          })}
        </TabsList>
        {cards.map((card) => (
          <TabsContent key={card.work_item_id} value={card.work_item_id} className="pt-3">
            <DecisionCardPanel card={card} />
          </TabsContent>
        ))}
      </Tabs>
    </div>
  );
}
