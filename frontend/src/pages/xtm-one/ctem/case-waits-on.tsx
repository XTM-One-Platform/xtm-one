// SPDX-License-Identifier: Apache-2.0

/**
 * What an open case waits on, as the server reads it (`waits_on`, `ctem_case_waits`, #7226): the
 * list's cell, its sort and its CSV, and the line of the Kanban card and of the case page. Nothing
 * here decides what a case waits on, so the four never disagree. An open case with no known next
 * step says so in warning tone, never "-", which reads as a case nobody lost.
 * Where no fleet can run, it says what a person does next instead (#7345).
 */
import { Icon } from "@filigran/design-system";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseSummary, CtemCaseWaitsOn } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { CatchUpCell } from "./CatchUpCell";
import { caseCatchUp, caseCatchUpCsv, caseCatchUpHint, caseCatchUpLabel, caseCatchUpSort } from "./case-catch-up";
import { CaseEvidenceReadCell } from "./case-evidence-read";
import { CaseNextCheckCell } from "./case-next-check";
import { caseWaitWho, caseWaitWhoLabel } from "./case-wait";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useLoopOff } from "./use-loop-off";

type WaitingCase = Pick<
  CtemCaseSummary,
  "state" | "waits_on" | "evidence_read" | "next_check" | "catch_up" | "catch_up_spent"
>;
type OwnerName = (id: string | null) => string | null;
type Translate = (key: string, values?: Record<string, string | number>) => string;

const DAY_MONTH = { day: "numeric", month: "short" } as const;
const DATE_TIME = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" } as const;

/** The kinds that say nobody will move the case: warning tone. */
const LOST: ReadonlySet<CtemCaseWaitsOn["kind"]> = new Set(["stalled", "spent", "none"]);

/** What a person does next on a case no fleet works (#7345). @i18n-keys */
const NEXT_BY_HAND = {
  new: "Next: start the case",
  analyzing: "Next: start the case",
  waiting_decision: "Next: take the decision",
  remediating: "Next: apply the fix",
  validating: "Next: record a validation",
  mitigated_watching: "Next: record a validation",
} as const;

/**
 * That next step where no fleet runs and nobody holds the case; null when the case waits on something else.
 * A reader who may not act on the case is told that it waits on a person (`onPerson`), never what to do.
 */
function useNextByHand(c: WaitingCase, onPerson: string): string | null {
  const { t_i18n } = useFormatter();
  const loopOff = useLoopOff();
  const { decide } = useCtemRights();
  if (!loopOff || !c.waits_on || !LOST.has(c.waits_on.kind)) return null;
  const next = NEXT_BY_HAND[c.state as keyof typeof NEXT_BY_HAND];
  if (!next) return null;
  return decide ? t_i18n(next) : onPerson;
}

/** The explanation behind a loop, ticket, none or unknown reading; a follow-up window never reads as a check. */
function waitsOnTip(wait: CtemCaseWaitsOn, date: string | null, t_i18n: Translate): string | null {
  if (wait.kind === "loop") return date ? t_i18n("The CTEM loop has been working on this case since {date}.", { date }) : null;
  if (wait.kind === "ticket") {
    const key = wait.ticket ?? "";
    return date
      ? t_i18n("Waits on ticket {key}. Its follow-up window ends on {date}. No check is scheduled.", { key, date })
      : t_i18n("Waits on ticket {key}. Its follow-up window is over. No check is scheduled.", { key });
  }
  if (wait.kind === "none") return t_i18n("No decision card, reminder, ticket or loop run is open on this case.");
  if (wait.kind === "unknown") return t_i18n("What this case waits on could not be read. Reload the page to try again.");
  return null;
}

/** The list's "Waits on" cell. */
export function CaseWaitsOnCell({ c, ownerName }: { c: WaitingCase; ownerName: OwnerName }) {
  const { t_i18n, intl } = useFormatter();
  const next = useNextByHand(c, caseWaitWhoLabel({ kind: "person" }, t_i18n));
  const wait = c.waits_on;
  // A closed case waits on nothing.
  if (!wait) return <span className="text-default-secondary">-</span>;
  if (next)
    return (
      <span className="block max-w-[9rem]" data-testid="ctem-case-waits-on" data-kind="by_hand" data-warning="false">
        <TruncatedText text={next} />
      </span>
    );
  if (wait.kind === "read") return <CaseEvidenceReadCell c={c} />;
  if (wait.kind === "check") return <CaseNextCheckCell c={c} />;
  if (wait.kind === "queued" || wait.kind === "spent") {
    const place = caseCatchUp(c);
    return <CatchUpCell reading={place} label={caseCatchUpLabel(place, t_i18n) ?? ""} hint={caseCatchUpHint(place, t_i18n)} />;
  }
  const day = wait.at ? intl.formatDate(wait.at, DAY_MONTH) : null;
  if (wait.kind === "decision") {
    // Never the raw `by`: a person by name, a role or policy in words, else "a person" (UX r1 B3 on #1515).
    const who = caseWaitWhoLabel(caseWaitWho(wait.by, ownerName), t_i18n);
    return (
      <span className="block max-w-[9rem]" data-testid="ctem-case-waits-on" data-kind={wait.kind}>
        <TruncatedText text={day ? t_i18n("{who}, since {date}", { who, date: day }) : who} />
      </span>
    );
  }
  const label =
    wait.kind === "loop"
      ? t_i18n("Loop at work")
      : wait.kind === "ticket"
        ? t_i18n("Ticket {key}", { key: wait.ticket ?? "" })
        : wait.kind === "stalled" && day
          ? t_i18n("Nobody, since {date}", { date: day })
          : wait.kind === "unknown"
            ? t_i18n("Not known (case wait)")
            : t_i18n("No next check");
  const date = wait.at ? intl.formatDate(wait.at, wait.kind === "ticket" ? DAY_MONTH : DATE_TIME) : null;
  return (
    <span
      className={cn("block max-w-[9rem]", LOST.has(wait.kind) && "text-feedback-warning-primary")}
      data-testid="ctem-case-waits-on"
      data-kind={wait.kind}
      data-warning={LOST.has(wait.kind) ? "true" : "false"}
    >
      <TruncatedText text={label} tip={waitsOnTip(wait, date, t_i18n) ?? undefined} />
    </span>
  );
}

/** The sentence of a decision wait: on whom, and since when. */
function decisionSentence(wait: CtemCaseWaitsOn, date: string | null, ownerName: OwnerName, t_i18n: Translate): string {
  const who = caseWaitWho(wait.by, ownerName);
  if (who.kind === "name") {
    return date ? t_i18n("Waits on {who} since {date}", { who: who.name, date }) : t_i18n("Waits on {who}", { who: who.name });
  }
  if (who.kind === "person") return date ? t_i18n("Waits on a person since {date}", { date }) : t_i18n("Waits on a person");
  return date ? t_i18n("Waits on a decision since {date}", { date }) : t_i18n("Waits on a decision");
}

/**
 * The line of a Kanban card and of the case page. An agent read and an armed reminder have their own
 * lines (`CaseEvidenceReadLine`, `CaseNextCheckLine`), drawn beside it: null for them.
 */
export function CaseWaitsOnLine({ c, ownerName, className }: { c: WaitingCase; ownerName: OwnerName; className?: string }) {
  const { t_i18n, intl } = useFormatter();
  const next = useNextByHand(c, t_i18n("Waits on a person"));
  const wait = c.waits_on;
  if (!wait || wait.kind === "read" || wait.kind === "check") return null;
  const date = wait.at ? intl.formatDate(wait.at, wait.kind === "ticket" ? DAY_MONTH : DATE_TIME) : null;
  const text = next
    ? next
    : wait.kind === "decision"
      ? decisionSentence(wait, date, ownerName, t_i18n)
      : wait.kind === "loop"
        ? t_i18n("Loop at work")
        : wait.kind === "ticket"
          ? t_i18n("Waits on ticket {key}", { key: wait.ticket ?? "" })
          : wait.kind === "stalled" && date
            ? t_i18n("Waits on nobody since {date}", { date })
            : wait.kind === "queued" || wait.kind === "spent"
              ? (caseCatchUpLabel(caseCatchUp(c), t_i18n) ?? "")
              : wait.kind === "unknown"
                ? t_i18n("What it waits on is not known")
                : t_i18n("No next check");
  return (
    <span
      className={cn(
        "flex min-w-0 items-center gap-1 content-caption",
        !next && (wait.kind === "decision" || LOST.has(wait.kind)) ? "text-feedback-warning-primary" : "text-default-secondary",
        className,
      )}
      data-testid="ctem-case-waits-on-line"
      data-kind={wait.kind}
    >
      <Icon name="clock" size={16} className="shrink-0" aria-hidden />
      <TruncatedText text={text} tip={(next ? null : waitsOnTip(wait, date, t_i18n)) ?? undefined} />
    </span>
  );
}

/** The sort value, as the server's own (`_wait_sort`): its date, the undated catch-up places after. */
export function caseWaitsOnSort(c: WaitingCase): string {
  const wait = c.waits_on;
  if (wait?.kind === "queued" || wait?.kind === "spent") return caseCatchUpSort(caseCatchUp(c));
  return wait?.at ?? "";
}

/** The CSV value. */
export function caseWaitsOnCsv(c: WaitingCase, ownerName: OwnerName, t_i18n: Translate): string {
  const wait = c.waits_on;
  if (!wait) return "";
  if (wait.kind === "decision") return caseWaitWhoLabel(caseWaitWho(wait.by, ownerName), t_i18n);
  if (wait.kind === "read") return `agent read ${c.evidence_read?.agent ?? ""}`.trim();
  if (wait.kind === "check") return `time ${wait.at ?? ""}`.trim();
  if (wait.kind === "ticket") return `ticket ${wait.ticket ?? ""}`.trim();
  if (wait.kind === "queued" || wait.kind === "spent") return caseCatchUpCsv(caseCatchUp(c));
  return { loop: "loop", stalled: "nobody", none: "no next check", unknown: "not known" }[wait.kind];
}
