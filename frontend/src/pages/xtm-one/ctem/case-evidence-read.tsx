// SPDX-License-Identifier: Apache-2.0

/**
 * The agent read an open case waits on (#4849): every open evidence request of the case is a
 * read a fleet member performs through a bound integration (`evidence_read` of the case reads,
 * `ctem_gate_order.agent_evidence_wait`). No decision is owed for it, so it is never said as
 * "Waiting for decision" or "A person": the read, the agent and the next attempt, in plain words.
 * Drawn by the list's "Waits on" column, the Kanban card and the case page.
 */
import { Icon } from "@filigran/design-system";
import { CTEM_OPEN_CASE_STATES, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { TruncatedText } from "@/components/ui/truncated-text";
import { cleanHeaderText, headerFullText, headerText } from "./case-header-text";

type Translate = (id: string, values?: Record<string, string | number>) => string;
type EvidenceRead = NonNullable<CtemCaseSummary["evidence_read"]>;

const OPEN_STATES: ReadonlySet<string> = new Set(CTEM_OPEN_CASE_STATES);
const DATE_TIME = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" } as const;

/** The agent read an open case waits on, else null (a closed case, or a case a person owes an answer). */
export function caseEvidenceRead(c: Pick<CtemCaseSummary, "state" | "evidence_read">): EvidenceRead | null {
  return c.evidence_read && OPEN_STATES.has(c.state) && c.state !== "waiting_decision" ? c.evidence_read : null;
}

/**
 * The sentence of an agent read: what is read, when it is tried next, and by which agent. Pure.
 * The next try comes first, as in the sibling "Next check {date}: {action}", so a cut card line still shows it.
 * `whole` keeps every name of a long list, for the tooltip of the cut line (UX r1 B1 on #5289).
 */
export function caseEvidenceReadSentence(read: EvidenceRead, date: string | null, t_i18n: Translate, whole = false): string {
  // The header guard (#5284): no id, no loop step, a long product or host list cut.
  const what =
    (whole
      ? headerFullText(read.what)
      : headerText(read.what, (count) => t_i18n("and {count, plural, one {# more} other {# more}}", { count }))) ?? "";
  const agent = cleanHeaderText(read.agent);
  if (!what) return agent ? t_i18n("Agent read by {agent}", { agent }) : t_i18n("Agent read (list cell)");
  if (agent && date) return t_i18n("Agent read, next try {date}, {agent}: {what}", { agent, date, what });
  if (agent) return t_i18n("Agent read by {agent}: {what}", { agent, what });
  if (date) return t_i18n("Agent read, next try {date}: {what}", { date, what });
  return t_i18n("Agent read: {what}", { what });
}

function useSentence(read: EvidenceRead | null, whole = false): string | null {
  const { t_i18n, intl } = useFormatter();
  if (!read) return null;
  const date = read.next_try_at ? intl.formatDate(read.next_try_at, DATE_TIME) : null;
  return caseEvidenceReadSentence(read, date, t_i18n, whole);
}

/**
 * The agent-read line of an open case (Kanban card, case page): icon and sentence. Null when none.
 * `lines` lets a narrow card wrap the sentence on two lines before it cuts.
 */
export function CaseEvidenceReadLine({
  c,
  className,
  lines,
}: {
  c: Pick<CtemCaseSummary, "state" | "evidence_read">;
  className?: string;
  lines?: 2;
}) {
  const read = caseEvidenceRead(c);
  const sentence = useSentence(read);
  const full = useSentence(read, true);
  if (!read || !sentence) return null;
  return (
    <span
      className={cn("flex min-w-0 gap-1 content-caption text-default-secondary", lines ? "items-start" : "items-center", className)}
      data-testid="ctem-case-evidence-read"
    >
      <Icon name="clock" size={16} className="shrink-0" aria-hidden />
      <TruncatedText text={sentence} lines={lines} full={full ?? undefined} />
    </span>
  );
}

/** The list's "Waits on" reading of a case waiting on an agent read: "Agent read", the sentence in the tooltip. */
export function CaseEvidenceReadCell({ c }: { c: Pick<CtemCaseSummary, "state" | "evidence_read"> }) {
  const { t_i18n } = useFormatter();
  const read = caseEvidenceRead(c);
  const sentence = useSentence(read, true);
  if (!read || !sentence) return null;
  return (
    <span className="block max-w-[8rem]" data-testid="ctem-case-evidence-read-cell">
      <TruncatedText text={t_i18n("Agent read (list cell)")} tip={sentence} />
    </span>
  );
}
