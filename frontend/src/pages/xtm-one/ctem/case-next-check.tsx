// SPDX-License-Identifier: Apache-2.0

/**
 * When the loop looks again at a deferred case, and for what (#4309): the case's
 * armed loop reminder (`next_check` of the case reads, `case_stall.with_next_check`).
 * Drawn on any open state by the Kanban card, the board, the list's "Waits on"
 * column and the case page, so a case the loop parked on a scheduled step never
 * reads as abandoned. A check due after the SLA due date reads in warning tone.
 */
import { Icon } from "@filigran/design-system";
import { CTEM_OPEN_CASE_STATES, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { ClampedText } from "@/components/ui/clamped-text";
import { TruncatedText } from "@/components/ui/truncated-text";
import { headerFullText, headerText } from "./case-header-text";

type Translate = (id: string, values?: Record<string, string | number>) => string;
type NextCheck = NonNullable<CtemCaseSummary["next_check"]>;

const OPEN_STATES: ReadonlySet<string> = new Set(CTEM_OPEN_CASE_STATES);

/** The armed loop reminder of an open case, else null (a closed case waits on nothing). */
export function caseNextCheck(c: Pick<CtemCaseSummary, "state" | "next_check">): NextCheck | null {
  return c.next_check && c.next_check.due_at && OPEN_STATES.has(c.state) ? c.next_check : null;
}

/**
 * "Next check {date}: {action}", or "Next check {date}" when the reminder names no step or an internal
 * one. The step goes through the header guard (#5284): no id, no loop step, a long host list cut;
 * `whole` keeps every host, for the tooltip of the cut line (UX r1 B1 on #5289).
 */
export function caseNextCheckSentence(check: NextCheck, date: string, t_i18n: Translate, whole = false): string {
  const action = whole
    ? headerFullText(check.action)
    : headerText(check.action, (count) => t_i18n("and {count, plural, one {# more} other {# more}}", { count }));
  return action ? t_i18n("Next check {date}: {action}", { date, action }) : t_i18n("Next check {date}", { date });
}

const DATE_TIME = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" } as const;
const DATE_ONLY = { day: "numeric", month: "short" } as const;

/**
 * The next-check line of an open case: clock icon, date and step; warning tone past the SLA. Null when none.
 * The after-SLA cue is a marker outside the truncation, so it never hides past the ellipsis and the
 * meaning is never carried by colour alone (UX r1 B2 on #4323); the cut sentence opens its tooltip.
 * A card or a row keeps one line; the case page wraps the sentence, where the reader looks for what the loop
 * waits for and what happens next (#6700). `wrap="whole"`, its Validation card, draws the sentence on as many
 * lines as it takes, the after-SLA cue at its end, brackets part of the translated phrase. `wrap="clamped"`,
 * its header, keeps to two lines with "Read more" and shrinks to 320 px before it takes a row of its own, so a
 * long step stays in the header height budget; the after-SLA cue sits outside the clamp, never cut (UX r4 B1
 * on #7383). `iconClassName` centres the clock on the first line where that line is taller than the icon.
 */
export function CaseNextCheckLine({
  c,
  className,
  iconClassName,
  wrap,
}: {
  c: Pick<CtemCaseSummary, "state" | "next_check">;
  className?: string;
  iconClassName?: string;
  wrap?: "whole" | "clamped";
}) {
  const { t_i18n, intl } = useFormatter();
  const check = caseNextCheck(c);
  if (!check) return null;
  const date = intl.formatDate(check.due_at, DATE_TIME);
  const sentence = caseNextCheckSentence(check, date, t_i18n);
  const full = caseNextCheckSentence(check, date, t_i18n, true);
  const cue = check.after_sla && (
    <span className="shrink-0 whitespace-nowrap" data-testid="ctem-case-next-check-after-sla">
      {t_i18n("after SLA (next check marker)")}
    </span>
  );
  // The clamped text is a block, which a span cannot hold.
  const Line = wrap === "clamped" ? "div" : "span";
  return (
    <Line
      className={cn(
        "flex min-w-0 gap-1 content-caption",
        wrap ? "items-start" : "items-center",
        wrap === "clamped" && "max-w-max flex-[1_1_320px]",
        check.after_sla ? "text-feedback-warning-primary" : "text-default-secondary",
        className,
      )}
      data-testid="ctem-case-next-check"
      data-after-sla={check.after_sla ? "true" : "false"}
    >
      <Icon name="clock" size={16} className={cn("shrink-0", iconClassName)} aria-hidden />
      {wrap === "clamped" ? (
        <>
          <ClampedText testId="ctem-case-next-check-text" type="content-caption" className="min-w-0">
            {full}
          </ClampedText>
          {cue}
        </>
      ) : wrap === "whole" ? (
        <span className="min-w-0 break-words">
          {check.after_sla ? t_i18n("{sentence} (after SLA)", { sentence: full }) : full}
        </span>
      ) : (
        <>
          <TruncatedText text={sentence} full={full} />
          {cue}
        </>
      )}
    </Line>
  );
}

/**
 * The list's "Waits on" reading of a deferred case, in the column's own style (UX r1 B1 on #4323):
 * "Next check {day month}" like its stall sibling, warning tone past the SLA; the time, the step and
 * the after-SLA wording are in the tooltip; capped at 8 rem so the column keeps its measured 130 px
 * and the table fits at 1728 without a sideways scroll. Null when none.
 */
export function CaseNextCheckCell({ c }: { c: Pick<CtemCaseSummary, "state" | "next_check"> }) {
  const { t_i18n, intl } = useFormatter();
  const check = caseNextCheck(c);
  if (!check) return null;
  const sentence = caseNextCheckSentence(check, intl.formatDate(check.due_at, DATE_TIME), t_i18n, true);
  const tip = check.after_sla ? t_i18n("{sentence} (after the SLA due date)", { sentence }) : sentence;
  return (
    <span
      className={cn("block max-w-[8rem]", check.after_sla && "text-feedback-warning-primary")}
      data-testid="ctem-case-next-check-cell"
      data-after-sla={check.after_sla ? "true" : "false"}
    >
      <TruncatedText text={t_i18n("Next check {date} (list cell)", { date: intl.formatDate(check.due_at, DATE_ONLY) })} tip={tip} />
    </span>
  );
}
