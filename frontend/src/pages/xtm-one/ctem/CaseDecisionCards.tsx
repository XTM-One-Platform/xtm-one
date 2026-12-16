// SPDX-License-Identifier: Apache-2.0

/**
 * The open decision cards of a case keyed outside `ctem:<x>:<case id>` (#5740): an execution fault, a PIR desk
 * card, a detection gap card, a rule's production change (`get_ctem_case.case_decisions`), shown in the
 * Remediation flow where they block the case, never in a generic list (Sam, 16 Dec 2026, on #5740).
 *
 * Several cards read as tabs, one per decision, with the count in the heading, so the person moves from one to
 * the next without leaving the case. Each tab holds the decision's title, what it asks, its state and an Open
 * card link; a card still waiting is answered in place with the unified decision card (`WorkItemDecisionCard`).
 * An answered card reads "Being applied" until its item is done or cancelled, when the backend stops listing it.
 * The artifacts of a decision (a drafted rule, an approved artefact) are #5742's: the tab leaves them to it.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Icon, Tabs, TabsContent, TabsList, TabsTrigger } from "@filigran/design-system";
import { WorkItemDecisionCard } from "@/components/work-items/WorkItemDecisionCard";
import type { CtemCaseDecisionCard } from "@/hooks/api/useCtemCasesApi";
import { useWorkItem } from "@/hooks/api/useWorkItemApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import { workItemPath } from "@/lib/task-routes";
import { waitsForAnswer } from "@/lib/work-item-context";
import { useOpenCaseDecision } from "./CaseDecisionDialog";
import { GateDecisionAnchor } from "./CaseGateDecision";
import { caseDecisionAnchor } from "./case-workers";

/** What each family asks, when its card holds no question of its own. */
const FAMILY_ASKS: Record<string, string> = {
  execution_fault: "Whether the failed execution is fixed or accepted, before the case's next re-run",
  pir_desk: "Whether the drafted intelligence change is approved",
  detection_gap: "How to close the detection gap the case found",
  rule_change: "Whether the detection rule goes to production",
};

function CardStateBadge({ waiting }: { waiting: boolean }) {
  const { t_i18n } = useFormatter();
  return (
    <Badge variant={waiting ? "warning" : "secondary"} className="shrink-0" data-testid="ctem-case-decision-card-state">
      {waiting ? t_i18n("Waiting for you") : t_i18n("Being applied")}
    </Badge>
  );
}

function DecisionCardPanel({ card }: { card: CtemCaseDecisionCard }) {
  const { t_i18n } = useFormatter();
  const { user, isAdmin } = useAuth();
  const navigate = useNavigate();
  const openDecision = useOpenCaseDecision();
  const read = useWorkItem(card.work_item_id);
  const item = read.data ?? null;
  const answerable = card.waiting && !!item && waitsForAnswer(item);
  const asks = item?.ask?.question || t_i18n(FAMILY_ASKS[card.family] ?? "A decision on this case");
  const open = () => (openDecision ? openDecision(card.work_item_id) : navigate(workItemPath(card.work_item_id)));
  return (
    <div className="flex min-w-0 flex-col gap-3" data-testid="ctem-case-decision-card" data-family={card.family} data-waiting={card.waiting}>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <span className="min-w-0 flex-1 font-medium break-words">{card.title || t_i18n("Decision")}</span>
        <CardStateBadge waiting={card.waiting} />
        <Button variant="outline" size="sm" className="gap-1.5" onClick={open} data-testid="ctem-case-decision-card-open">
          <Icon name={openDecision ? "maximize-2" : "external-link"} size={16} aria-hidden />
          {t_i18n("Open card")}
        </Button>
      </div>
      <span className="text-default-secondary break-words" data-testid="ctem-case-decision-card-asks">
        {asks}
      </span>
      {answerable && item && (
        <GateDecisionAnchor gate={caseDecisionAnchor(card.work_item_id)}>
          <WorkItemDecisionCard
            item={item}
            inCase
            canAnswer={mayAnswerCaseGate(item, user, Boolean(isAdmin))}
            readOnlyNote={t_i18n("Only an administrator or a member of a group whose role carries Decide on CTEM cases can answer this decision.")}
            onAnswered={() => void read.refetch()}
          />
        </GateDecisionAnchor>
      )}
      {!card.waiting && (
        <span className="content-compact text-default-secondary" data-testid="ctem-case-decision-card-applying">
          {t_i18n("Decision recorded. The loop is applying it.")}
        </span>
      )}
    </div>
  );
}

export function CaseDecisionCards({ decisions }: { decisions: readonly CtemCaseDecisionCard[] | undefined }) {
  const { t_i18n } = useFormatter();
  const cards = decisions ?? [];
  const [active, setActive] = useState<string | null>(null);
  if (cards.length === 0) return null;
  const waiting = cards.filter((c) => c.waiting).length;
  const heading = (
    <span className="text-default-secondary" data-testid="ctem-case-decision-cards-count">
      {t_i18n("{count, plural, one {# decision} other {# decisions}} on this case, {waiting, plural, =0 {none waiting for you} other {# waiting for you}}", {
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
        <TabsList className="max-w-full overflow-x-auto" aria-label={t_i18n("Decisions on this case")}>
          {cards.map((card, i) => (
            <TabsTrigger key={card.work_item_id} value={card.work_item_id} data-testid="ctem-case-decision-card-tab" title={card.title ?? undefined}>
              <span className="max-w-[180px] truncate">{card.title || t_i18n("Decision {n}", { n: i + 1 })}</span>
              {card.waiting && <span aria-hidden className="ml-1.5 size-2 shrink-0 rounded-full bg-feedback-warning-primary" />}
            </TabsTrigger>
          ))}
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
