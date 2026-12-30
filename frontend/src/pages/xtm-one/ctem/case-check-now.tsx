// SPDX-License-Identifier: Apache-2.0

/**
 * "Check now" on the page of an open case (#7377): a person asks for a fresh check of that one case beside
 * its next check, and the page says what the check is doing, then what it read. The server decides whether
 * one can be asked (`check` of the case read); a disabled button always says why. A failed read is said as
 * failed, never as zero devices.
 */
import { Icon, Spinner } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Tip } from "@/components/ui/tooltip";
import {
  CTEM_OPEN_CASE_STATES,
  useCheckCtemCase,
  type CtemCaseCheck,
  type CtemCaseDetail,
} from "@/hooks/api/useCtemCasesApi";
import { useAgenticAIEnabled } from "@/hooks/usePlatformConfig";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { CASE_CHAT_AI_OFF } from "./case-chat";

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
  const aiEnabled = useAgenticAIEnabled();
  const ask = useCheckCtemCase(c.id);
  if (!c.check || !canAct || !OPEN_STATES.has(c.state)) return null;
  const blocked = caseCheckBlocked(c.check, now);
  const reason = !aiEnabled
    ? t_i18n(CASE_CHAT_AI_OFF)
    : blocked
      ? t_i18n(CASE_CHECK_REASON[blocked.reason], {
          time: blocked.until ? intl.formatTime(blocked.until, { hour: "2-digit", minute: "2-digit" }) : "",
        })
      : null;
  return (
    <Tip content={reason ?? t_i18n("Read the source again for this case now. The planned next check stays.")} wrap="auto">
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="shrink-0 gap-1.5"
        disabled={reason !== null || ask.isPending}
        onClick={() => ask.mutate()}
        data-testid="ctem-case-check-now"
      >
        <Icon name="refresh-cw" size={16} aria-hidden />
        {t_i18n("Check now")}
      </Button>
    </Tip>
  );
}

/** What the last check of an open case is doing or read; null when nobody asked for one. */
export function CaseCheckResult({ c }: { c: CheckedCase }) {
  const { t_i18n, intl } = useFormatter();
  const last = c.check?.last;
  if (!last || !OPEN_STATES.has(c.state)) return null;
  const line = "flex min-w-0 basis-full items-start gap-1 content-caption";
  if (last.state === "running") {
    return (
      <span className={`${line} text-default-secondary`} role="status" data-testid="ctem-case-check-result" data-state="running">
        <Spinner size="sm" label={t_i18n("Loading")} />
        <span className="min-w-0 break-words">{t_i18n("Checking this case: reading its source again")}</span>
      </span>
    );
  }
  const date = intl.formatDate(last.read_at ?? last.requested_at, DATE_TIME);
  const failed = last.state === "failed";
  const sentences = failed
    ? [
        last.source
          ? t_i18n("Check of {date} failed: {source} could not be read.", { date, source: last.source })
          : t_i18n("Check of {date} failed: it ended with no result.", { date }),
      ]
    : [t_i18n("Checked {date}: {source} was read.", { date, source: last.source ?? "" })];
  if (!failed && last.devices_read) {
    sentences.push(
      t_i18n("{count, plural, =0 {No device read is still open.} one {# device is still open.} other {# devices are still open.}}", {
        count: last.devices_open ?? 0,
      }),
    );
  }
  if (!failed && last.devices_not_read) {
    sentences.push(
      t_i18n("{count, plural, =0 {Every open device was read.} one {# open device was not read.} other {# open devices were not read.}}", {
        count: last.devices_not_read,
      }),
    );
  }
  if (last.summary) sentences.push(last.summary);
  return (
    <span
      className={`${line} ${failed ? "text-feedback-warning-primary" : "text-default-secondary"}`}
      role="status"
      data-testid="ctem-case-check-result"
      data-state={last.state}
    >
      <Icon name={failed ? "triangle-alert" : "circle-check"} size={16} className="shrink-0" aria-hidden />
      <span className="min-w-0 break-words">{sentences.join(" ")}</span>
    </span>
  );
}
