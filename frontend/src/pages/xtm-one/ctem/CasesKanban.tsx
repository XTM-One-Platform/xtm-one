// SPDX-License-Identifier: Apache-2.0

/**
 * The Kanban view of the CTEM Cases list (#1503, dev-docs/ctem-cases.md section 7.2):
 * the list's rows (its quick filters, search and filters applied) as columns, by
 * status in lifecycle order or by CTEM phase. Each card: title, urgency,
 * owner, SLA or due, what a case waiting for decision waits on and since
 * when, and the next check of a case the loop deferred (#4309). In the status
 * layout a card is dragged to another column to change its status; a move the
 * rules refuse (cases-kanban.kanbanDropRefusal) is refused before any request
 * with its reason, and the API's own refusal is shown the same way. The columns scroll sideways inside the view, never the page.
 */
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { CompactFigure } from "@/components/ui/compact-figure";
import { KanbanBoard } from "@/components/ui/kanban-board";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useToast } from "@/components/ui/toast";
import { useMoveCtemCase, type CtemCaseState, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { exactCount, formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import { caseGroupLabel } from "./cases-grouping";
import { kanbanColumns, kanbanColumnTotal, kanbanDropRefusal, kanbanDropUpdate, type KanbanColumnsBy } from "./cases-kanban";
import { CaseLoopLine, CaseUrgencyChip } from "./case-loop";
import { CaseOwner, CaseStateChip } from "./cases-shared";
import { caseWaitWho } from "./case-wait";
import { CaseNextCheckLine } from "./case-next-check";
import { CaseEvidenceReadLine } from "./case-evidence-read";
import { caseDueFlags } from "./cases-due";

interface CasesKanbanProps {
  cases: CtemCaseSummary[];
  by: KanbanColumnsBy;
  now: number;
  meId: string | null;
  ownerName: (id: string | null) => string | null;
  /** The name of a team owning a case alone (#5271). */
  teamName: (id: string | null | undefined) => string | null;
  /**
   * Every match per column as the server counts it (#6141, UX r1 B1 on #6147): the board holds one page of
   * the matches, so a header counts the column's matches, never the cards it holds.
   */
  counts?: Readonly<Record<string, number>>;
  /** The list filtered on one column, where a column cut short sends for the rest; null: no link. */
  columnHref?: (key: string) => string | null;
}

function KanbanCard({
  c,
  by,
  now,
  ownerName,
  teamName,
}: {
  c: CtemCaseSummary;
  by: KanbanColumnsBy;
  now: number;
  ownerName: (id: string | null) => string | null;
  teamName: (id: string | null | undefined) => string | null;
}) {
  const { t_i18n, intl } = useFormatter();
  // Red only when the date drawn has passed; a chosen date after a passed SLA stays neutral, the SLA line says it.
  const overdue = caseDueFlags(c, now).includes("overdue") && Boolean(c.due_at) && Date.parse(c.due_at ?? "") <= now;
  const wait = c.state === "waiting_decision" ? c.waiting_on : null;
  // Never the raw `by` (UX r1 B3 on #1515): a person by name, else "a person" or "a decision".
  const who = wait ? caseWaitWho(wait.by, ownerName) : null;
  const since = wait?.since ? intl.formatDate(wait.since, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : null;
  return (
    <Link
      to={`/ctem/cases/${c.id}`}
      className="flex min-w-0 flex-col gap-1.5 p-2.5 hover:bg-elevation-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
    >
      {/* A demo copy reads exactly like a live case: no mark on its card (#3528). */}
      <TruncatedText text={c.title} className="content-base font-medium" />
      <span className="flex min-w-0 flex-wrap items-center gap-2 content-caption text-default-secondary">
        <CaseUrgencyChip severity={c.severity} priority={c.priority} />
        {by === "phase" && <CaseStateChip state={c.state} />}
        {c.due_at && (
          <span className={cn("whitespace-nowrap", overdue && "text-feedback-error-tertiary")}>
            {t_i18n("Due {date}", { date: intl.formatDate(c.due_at, { day: "numeric", month: "short" }) })}
          </span>
        )}
      </span>
      <span className="min-w-0 content-caption">
        <CaseOwner name={ownerName(c.owner_user_id)} team={teamName(c.owner_group_id)} />
      </span>
      {wait && (
        <span className="flex min-w-0 items-center gap-1 content-caption text-feedback-warning-primary" data-testid="ctem-cases-kanban-waits">
          <Icon name="clock" size={16} className="shrink-0" aria-hidden />
          <TruncatedText
            text={
              who?.kind === "name"
                ? since
                  ? t_i18n("Waits on {who} since {date}", { who: who.name, date: since })
                  : t_i18n("Waits on {who}", { who: who.name })
                : who?.kind === "person"
                  ? since
                    ? t_i18n("Waits on a person since {date}", { date: since })
                    : t_i18n("Waits on a person")
                  : since
                    ? t_i18n("Waits on a decision since {date}", { date: since })
                    : t_i18n("Waits on a decision")
            }
          />
        </span>
      )}
      {/* The agent read the case waits on, never a person (#4849). */}
      <CaseEvidenceReadLine c={c} lines={2} />
      {/* When the loop looks again at a deferred case, and for what (#4309), on any open state. */}
      <CaseNextCheckLine c={c} />
      <CaseLoopLine c={c} now={now} />
    </Link>
  );
}

export function CasesKanban({ cases, by, now, meId, ownerName, teamName, counts, columnHref }: CasesKanbanProps) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const move = useMoveCtemCase();
  const columns = kanbanColumns(by, cases, counts);

  const onMove = (c: CtemCaseSummary, target: string) => {
    const state = target as CtemCaseState;
    const refused = kanbanDropRefusal(c, state, meId);
    if (refused) {
      toast({ title: t_i18n("Move refused"), description: t_i18n(refused), variant: "error" });
      return;
    }
    move.mutate(
      { id: c.id, ...kanbanDropUpdate(c, state, meId) },
      { onError: (err) => toast({ title: t_i18n("Move refused"), description: err.message, variant: "error" }) },
    );
  };

  return (
    <KanbanBoard
      testId="ctem-cases-kanban"
      cardTestId="ctem-cases-kanban-card"
      boardAttributes={{ "data-columns-by": by }}
      cardAttributes={(c) => ({ "data-case": c.id })}
      emptyLabel={t_i18n("No case")}
      getId={(c) => c.id}
      // In the status layout a card is dragged to another column to change its status.
      onMove={by === "state" ? onMove : undefined}
      columns={[...columns.entries()].map(([key, list]) => {
        const label = t_i18n(caseGroupLabel(by, key));
        const total = kanbanColumnTotal(key, list.length, counts);
        const href = columnHref?.(key) ?? null;
        return {
          key,
          label,
          header: by === "state" ? <CaseStateChip state={key as CtemCaseState} /> : undefined,
          items: list,
          total,
          // A column cut short says so and links to the list of its cases, never "No case" (#6141).
          more: (
            <p className="flex flex-col gap-0.5 py-2 text-center content-caption text-default-secondary" data-testid="ctem-cases-kanban-more">
              {/* Compact from 1,000, the exact figures on hover (UX r2 B1 on #6147). */}
              <CompactFigure exact={t_i18n("Showing {shown} of {total}", { shown: exactCount(intl.locale, list.length), total: exactCount(intl.locale, total) })}>
                {t_i18n("Showing {shown} of {total}", { shown: formatCount(intl.locale, list.length), total: formatCount(intl.locale, total) })}
              </CompactFigure>
              {href && (
                <Link to={href} className="text-feedback-info-primary hover:underline">
                  {t_i18n("See all results")}
                </Link>
              )}
            </p>
          ),
        };
      })}
      renderCard={(c) => <KanbanCard c={c} by={by} now={now} ownerName={ownerName} teamName={teamName} />}
    />
  );
}
