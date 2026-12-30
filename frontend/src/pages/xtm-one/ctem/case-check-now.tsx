// SPDX-License-Identifier: Apache-2.0

/**
 * "Check now" on the page of an open case (#7377): a person asks for a fresh check of that one case beside
 * its next check, and the page says what the check is doing, then what it read. The server decides whether
 * one can be asked (`check` of the case read); a disabled button always says why. A failed read is said as
 * failed, never as zero devices.
 */
import { useEffect, useRef } from "react";
import { Icon, Spinner } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { ClampedText } from "@/components/ui/clamped-text";
import { Tip } from "@/components/ui/tooltip";
import {
  CTEM_OPEN_CASE_STATES,
  useCheckCtemCase,
  type CtemCaseCheck,
  type CtemCaseDetail,
} from "@/hooks/api/useCtemCasesApi";
import { useAiActionDisabled, useAiDisabledReason } from "@/hooks/useAiDisabled";
import { useAgenticAIEnabled } from "@/hooks/usePlatformConfig";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { CASE_CHAT_AI_OFF } from "./case-chat";
import { CountedText } from "./CaseAssetsCard";
import { headerFullText, headerText } from "./case-header-text";

type CheckedCase = Pick<CtemCaseDetail, "id" | "state" | "check">;
type Reason = NonNullable<CtemCaseCheck["unavailable"]>["reason"];

const OPEN_STATES: ReadonlySet<string> = new Set(CTEM_OPEN_CASE_STATES);
const DATE_TIME = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" } as const;

/** Why the button is disabled, by the server's reason; `recent` names when it opens again. @i18n-keys */
const CASE_CHECK_REASON = {
  running: "A check of this case is running",
  recent: "This case was asked to run less than 10 minutes ago. You can check it again at {time}.",
  no_fleet: "No active fleet runs this case. An administrator can turn one on in Fleets.",
  no_automation: "The fleet that runs this case has no active automation for checks. An administrator can turn it on in Fleets.",
} as const satisfies Record<Reason, string>;

/** The server's reason, dropped once the 10 minutes it names are over. */
export function caseCheckBlocked(check: CtemCaseCheck, now: number): CtemCaseCheck["unavailable"] {
  const why = check.unavailable;
  if (why?.reason === "recent" && why.until && Date.parse(why.until) <= now) return null;
  return why;
}

/** The button of an open case, for a reader who may change cases. */
export function CaseCheckNowButton({ c, canAct }: { c: CheckedCase; canAct: boolean }) {
  const { t_i18n, intl } = useFormatter();
  const now = useNow();
  // Two answers: the administrator's switch (platform or group), then the licence. The server refuses on either.
  const aiOff = useAiActionDisabled();
  const aiOffReason = useAiDisabledReason();
  const licensed = useAgenticAIEnabled();
  const ask = useCheckCtemCase(c.id);
  const button = useRef<HTMLButtonElement>(null);
  const byKeyboard = useRef(false);
  const { isPending } = ask;
  // The button turns disabled under the focus: a keyboard click moves it to the wrapper, which says the reason.
  useEffect(() => {
    if (!isPending || !byKeyboard.current) return;
    byKeyboard.current = false;
    button.current?.parentElement?.focus();
  }, [isPending]);
  if (!c.check || !canAct || !OPEN_STATES.has(c.state)) return null;
  const blocked = caseCheckBlocked(c.check, now);
  const reason =
    aiOffReason ??
    (!licensed
      ? t_i18n(CASE_CHAT_AI_OFF)
      : blocked
        ? t_i18n(CASE_CHECK_REASON[blocked.reason], {
            time: blocked.until ? intl.formatTime(blocked.until, { hour: "2-digit", minute: "2-digit" }) : "",
          })
        : null);
  return (
    <Tip content={reason ?? t_i18n("Read the source again for this case now. The planned next check stays.")} wrap="auto">
      <Button
        ref={button}
        type="button"
        variant="outline"
        size="sm"
        className="shrink-0 gap-1.5"
        disabled={aiOff || reason !== null || isPending}
        onClick={(e) => {
          byKeyboard.current = e.detail === 0;
          ask.mutate();
        }}
        data-testid="ctem-case-check-now"
      >
        <Icon name="refresh-cw" size={16} aria-hidden />
        {t_i18n("Check now")}
      </Button>
    </Tip>
  );
}

/** A line of the header's fact row: it ends the row a fact wrapped onto when 720 px are left there, else takes its own. */
const LINE = "flex min-w-0 flex-[1_1_720px] items-start gap-1 content-caption";

/** What parts a sentence from the next one: nothing after a full-width stop (Japanese), else a space. */
const sentenceGap = (before: string): string => (/[。！？]$/.test(before) ? "" : " ");
const joinSentences = (parts: readonly string[]): string =>
  parts.filter(Boolean).reduce((text, next) => (text ? `${text}${sentenceGap(text)}${next}` : next), "");

/** What the last check of an open case is doing or read; null when nobody asked for one. */
export function CaseCheckResult({ c }: { c: CheckedCase }) {
  const { t_i18n, intl } = useFormatter();
  const last = c.check?.last;
  if (!last || !OPEN_STATES.has(c.state)) return null;
  if (last.state === "running") {
    return (
      <span className={`${LINE} text-default-secondary`} role="status" data-testid="ctem-case-check-result" data-state="running">
        <Spinner size="sm" label={t_i18n("Loading")} />
        <span className="min-w-0 break-words">{t_i18n("Checking this case: reading its source again")}</span>
      </span>
    );
  }
  const date = intl.formatDate(last.read_at ?? last.requested_at, DATE_TIME);
  const failed = last.state === "failed";
  const lead = !failed
    ? t_i18n("Checked {date}: {source} was read.", { date, source: last.source ?? "" })
    : last.source
      ? t_i18n("Check of {date} failed: {source} could not be read.", { date, source: last.source })
      : t_i18n("Check of {date} failed: it ended with no result.", { date });
  const { devices_read: read, devices_open: open, devices_not_read: notRead } = last;
  const counts = (figure: (count: number) => string): string =>
    joinSentences([
      read
        ? t_i18n(
            "{count, plural, =0 {No device read is still open.} one {{shown} device is still open.} other {{shown} devices are still open.}}",
            { count: open ?? 0, shown: figure(open ?? 0) },
          )
        : "",
      notRead
        ? t_i18n(
            "{count, plural, =0 {Every open device was read.} one {{shown} open device was not read.} other {{shown} open devices were not read.}}",
            { count: notRead, shown: figure(notRead) },
          )
        : "",
    ]);
  const counted = !failed && Boolean(read || notRead);
  // The agent's words go through the header guard, as the next check beside them (#5284): no id, no tool name.
  const summary = headerText(last.summary, (count) => t_i18n("and {count, plural, one {# more} other {# more}}", { count }));
  const whole = headerFullText(last.summary);
  // The platform's facts first, so the clamp never hides them; the agent's words last.
  const line = (words: string | null) => (
    <>
      {lead}
      {counted && (
        <>
          {sentenceGap(lead)}
          <CountedText write={counts} />
        </>
      )}
      {/* The guard drops the last stop; the words close a run of sentences here. */}
      {words && `${sentenceGap(lead)}${words}${/[.!?。！？]$/.test(words) ? "" : "."}`}
    </>
  );
  return (
    <div
      className={`${LINE} ${failed ? "text-feedback-warning-primary" : "text-default-secondary"}`}
      data-testid="ctem-case-check-result"
      data-state={last.state}
    >
      <Icon name={failed ? "triangle-alert" : "circle-check"} size={16} className="shrink-0" aria-hidden />
      <ClampedText
        testId="ctem-case-check-text"
        type="content-caption"
        role="status"
        oneLineWide
        className="min-w-0"
        full={whole !== summary ? line(whole) : undefined}
      >
        {line(summary)}
      </ClampedText>
    </div>
  );
}
