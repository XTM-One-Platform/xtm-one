// SPDX-License-Identifier: Apache-2.0

/**
 * When the loop looks again at a deferred case, and for what (#4309): the case's
 * armed loop reminder (`next_check` of the case reads, `ctem_case_stall.with_next_check`).
 * Drawn on any open state by the Kanban card, the board, the list's "Waits on"
 * column and the case page, so a case the loop parked on a scheduled step never
 * reads as abandoned. A check due after the SLA due date reads in warning tone.
 */
import { Icon } from "@filigran/design-system";
import { CTEM_OPEN_CASE_STATES, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { TruncatedText } from "@/components/ui/truncated-text";

type Translate = (id: string, values?: Record<string, string | number>) => string;
type NextCheck = NonNullable<CtemCaseSummary["next_check"]>;

const OPEN_STATES: ReadonlySet<string> = new Set(CTEM_OPEN_CASE_STATES);

/** The armed loop reminder of an open case, else null (a closed case waits on nothing). */
export function caseNextCheck(c: Pick<CtemCaseSummary, "state" | "next_check">): NextCheck | null {
  return c.next_check && c.next_check.due_at && OPEN_STATES.has(c.state) ? c.next_check : null;
}

/** "Next check {date}: {action}", or "Next check {date}" when the reminder names no step. */
export function caseNextCheckSentence(check: NextCheck, date: string, t_i18n: Translate): string {
  return check.action ? t_i18n("Next check {date}: {action}", { date, action: check.action }) : t_i18n("Next check {date}", { date });
}

/** The next-check line of an open case: clock icon, date and step; warning tone past the SLA. Null when none. */
export function CaseNextCheckLine({ c, className }: { c: Pick<CtemCaseSummary, "state" | "next_check">; className?: string }) {
  const { t_i18n, intl } = useFormatter();
  const check = caseNextCheck(c);
  if (!check) return null;
  const date = intl.formatDate(check.due_at, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const sentence = caseNextCheckSentence(check, date, t_i18n);
  const text = check.after_sla ? `${sentence} ${t_i18n("(after the SLA due date)")}` : sentence;
  return (
    <span
      className={cn(
        "flex min-w-0 items-center gap-1 content-caption",
        check.after_sla ? "text-feedback-warning-primary" : "text-default-secondary",
        className,
      )}
      data-testid="ctem-case-next-check"
      data-after-sla={check.after_sla ? "true" : "false"}
    >
      <Icon name="clock" size={16} className="shrink-0" aria-hidden />
      <TruncatedText text={text} />
    </span>
  );
}
