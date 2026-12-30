// SPDX-License-Identifier: Apache-2.0

/**
 * The decision record of one CTEM gate (#1518, v3 #4805): one decision line (the
 * outcome chip, who chose which option, the date, a small link to the decision),
 * the quoted comment under it, and a "Details" disclosure, closed by default,
 * with who asked, of whom, when, the wait, the channel and what ran next. A
 * waiting, expired or cancelled gate keeps its sentences: what it means and what
 * happens next. Read from the resolved record `GET /ctem-cases/{id}` serves
 * (`gates`, `case_gate_records.resolve`). An answered decision always
 * reads as answered, whether or not the case recorded the answer yet. Used by
 * Analyst review, Validation and Remediation decision, and exported for the
 * History. Never prints a raw id or a raw option key: a person the viewer may
 * not see is "a person", a CTEM option key reads by its label.
 */
import type * as React from "react";
import { Link as RouterLink } from "react-router-dom";
import { Link, type IconName } from "@filigran/design-system";
import { ToneBadge, type HotTone } from "@/components/ui/tone-badge";
import type { GateApplyingPhase } from "./gate-applying";
import type {
  CtemCaseEvent,
  CtemCaseGateRecipient,
  CtemCaseGateRecord,
  CtemCaseGateStatus,
  CtemCaseState,
} from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { IN_APP_LINK_CLASS } from "@/components/ui/in-app-link";
import { workItemPath } from "@/lib/task-routes";
import { useOpenCaseDecision } from "./CaseDecisionDialog";
import { caseEventLabel, setApartNoteText } from "./case-events";
import { PQC_DEADLINE_RISK_LABELS, pqcDeadlineRiskOf, pqcDeadlineRiskText } from "./pqc-compliance";
import { GATE_LABEL, GATE_OUTCOME_LABEL, GATE_REASON_LABEL, freeTextAnswer, isGateOutcome, isUserId, latestGate } from "./case-gates";
import { CASE_FACT_ICON, CaseFactChip, CaseIcon, actorIcon } from "./case-icons";
import { CASE_STATE_LABEL, CaseStateChip } from "./cases-shared";
import { CaseDetailsDisclosure } from "./CaseDetailsDisclosure";

/**
 * What the chip says: the record's status, an answer read by the meaning of
 * the option chosen (approved, rejected, deferred), "answered" only when the
 * option has no known meaning.
 */
export type GateChip = Exclude<CtemCaseGateStatus, "answered"> | "approved" | "rejected" | "deferred" | "answered";

/** A chip in words. @i18n-keys */
const GATE_CHIP_LABEL = {
  waiting: "Waiting",
  answered: "Answered",
  approved: "Approved",
  rejected: "Rejected",
  deferred: "Deferred",
  passed_automatically: "Passed automatically",
  expired: "Expired",
  cancelled: "Cancelled",
} as const satisfies Record<GateChip, string>;

const GATE_CHIP_TONE: Record<GateChip, HotTone> = {
  waiting: "yellow",
  answered: "neutral",
  approved: "green",
  rejected: "red",
  deferred: "neutral",
  passed_automatically: "blue",
  expired: "orange",
  cancelled: "neutral",
};

const GATE_CHIP_ICON: Record<GateChip, IconName> = {
  waiting: "clock",
  answered: "circle-check",
  approved: "circle-check",
  rejected: "circle-x",
  deferred: "clock",
  passed_automatically: "zap",
  expired: "triangle-alert",
  cancelled: "ban",
};

/**
 * The chip of a decided gate on the case page (#5346, Sam 13 Dec 2026): a person's answer reads "Decision taken"
 * whatever its meaning (the tone keeps it), a policy pass, an expiry or a withdrawal names its outcome.
 */
const DECIDED_CHIP: ReadonlySet<GateChip> = new Set(["answered", "approved", "rejected", "deferred"]);

/** What an outcome means, one sentence per chip. @i18n-keys */
const GATE_CHIP_MEANING = {
  waiting: "The case waits for this decision before the step runs.",
  answered: "A person answered: the option chosen sets what runs next.",
  approved: "A person approved: the step was allowed to run.",
  rejected: "A person refused: the step did not run as planned.",
  deferred: "A person put the step on hold.",
  passed_automatically: "No person was needed: the policy allowed the step.",
  expired: "Nobody answered before the deadline: the step did not run.",
  cancelled: "The decision was withdrawn before an answer.",
} as const satisfies Record<GateChip, string>;

/**
 * The CTEM gate option keys the agents write, by their label: a record whose
 * ask did not list its option (`option.label` null) never reads the raw key.
 * @i18n-keys
 */
const GATE_OPTION_LABEL = {
  approve: "Approve",
  reject: "Reject",
  safe_only: "Run the read-only checks only",
  retry_in_draft: "Rework the package as a draft",
  hold: "Hold",
  not_approved: "Not approved",
} as const;

const OPTION_LABEL: Readonly<Record<string, string>> = GATE_OPTION_LABEL;

/** The first word of an option key or label that tells its meaning. */
const ANSWER_MEANING: ReadonlyArray<[RegExp, "approved" | "rejected" | "deferred"]> = [
  [/^(approve[ds]?|approval|accept(ed|s)?|allow(ed|s)?|yes|go|confirm(ed|s)?)$/, "approved"],
  [/^(reject(ed|s)?|decline[ds]?|deny|denied|refuse[ds]?|no|block(ed|s)?)$/, "rejected"],
  [/^(defer(red|s)?|postpone[ds]?|later|snooze[ds]?|wait|hold)$/, "deferred"],
];

/** Whole option keys whose first word does not tell their meaning. */
const KEY_MEANING: Readonly<Record<string, "approved" | "rejected" | "deferred">> = { not_approved: "rejected" };

function meaningOf(text: string | null | undefined): "approved" | "rejected" | "deferred" | null {
  const whole = (text ?? "").trim().toLowerCase();
  if (KEY_MEANING[whole]) return KEY_MEANING[whole];
  const word = whole.split(/[^a-z]+/)[0] ?? "";
  return ANSWER_MEANING.find(([pattern]) => pattern.test(word))?.[1] ?? null;
}

/** The chip of a record: an answer by the meaning of its option key, else its label, else "answered". */
export function gateChipOf(record: Pick<CtemCaseGateRecord, "status" | "option">): GateChip {
  if (record.status !== "answered") return record.status;
  // A free-text answer has no option, so no meaning to read from a key (#4126).
  if (freeTextAnswer(record.option?.key)) return "answered";
  return meaningOf(record.option?.key) ?? meaningOf(record.option?.label) ?? "answered";
}

/** The catalog id of an option: its own label, else the known CTEM key, else null (drawn "Option {option}"). */
export function gateOptionLabel(option: CtemCaseGateRecord["option"]): string | null {
  if (!option || freeTextAnswer(option.key)) return null;
  return option.label || OPTION_LABEL[option.key.toLowerCase()] || null;
}

/** A gate answer the case names by a word, not by a person (the analyst's mark, the tools' "a person"). */
const NOT_A_NAME = /analyst'?s? mark|^a person$/i;

/**
 * Who answered a gate when the record cannot name them (the decision row is
 * unreadable to the viewer, or the answer came as free text): the page
 * directory's name of the answering id, else the History actor when a person
 * wrote the `gate answered` event, else the name the event gives as free text,
 * else null ("a person"). Never the agent that recorded the answer (#2256): an
 * agent records a person's answer, it does not decide it.
 */
export function gateAnswererName(
  record: Pick<CtemCaseGateRecord, "key" | "answered_by">,
  history: readonly CtemCaseEvent[] | undefined,
  personName?: (id: string) => string | null,
): string | null {
  if (record.answered_by?.name) return record.answered_by.name;
  const byId = record.answered_by ? personName?.(record.answered_by.id) : null;
  if (byId) return byId;
  const event = history ? latestGate(history, record.key) : null;
  if (event?.to !== "answered") return null;
  const reason = event.reason?.trim() ?? "";
  const byReason = isUserId(reason) ? personName?.(reason) : null;
  if (byReason) return byReason;
  if (event.actor_type !== "agent" && event.actor_name) return event.actor_name;
  return reason && !isUserId(reason) && !NOT_A_NAME.test(reason) ? reason : null;
}

/** The channel an answer came from (`decision_router.SURFACES`). @i18n-keys */
const GATE_SURFACES = {
  router: "XTM One",
  web: "XTM One",
  inbox: "Inbox",
  bell: "Notification bell",
  push: "Push notification",
  mail: "Email",
  email: "Email",
  teams_card: "Teams card",
  teams_chat: "Teams chat",
  teams_channel: "Teams channel",
  slack_card: "Slack card",
  whatsapp_card: "WhatsApp card",
  google_chat_card: "Google Chat card",
  google_chat: "Google Chat",
} as const;

const GATE_SURFACE_LABEL: Readonly<Record<string, string>> = GATE_SURFACES;

/** Why a gate passed without a person, the kinds outside GATE_REASON_LABEL. @i18n-keys */
const EXTRA_REASON_LABEL = {
  fleet_level: "The fleet runs this gate without a person",
} as const;

/** Who a decision was asked of when the viewer may not see the name. @i18n-keys */
const RECIPIENT_LABEL = {
  user: "A person",
  group: "A group",
  company: "Everyone in the company",
  admins: "Administrators",
} as const;

/** The record of one gate key among the case's `gates`, or null (an API older than #1524 serves none). */
export function gateRecordOf(gates: readonly CtemCaseGateRecord[] | undefined, key: string): CtemCaseGateRecord | null {
  return gates?.find((g) => g.key === key) ?? null;
}

/** The reason of a policy pass in words (the catalog key and its values), or null. */
export function gateRecordReason(reason: CtemCaseGateRecord["reason"]): { id: string; values?: Record<string, string> } | null {
  if (!reason || reason.kind === "person") return null;
  if (reason.kind === "runbook") return { id: GATE_REASON_LABEL.runbook, values: { runbook: reason.runbook ?? "" } };
  if (reason.kind === "within_threshold" || reason.kind === "above_threshold" || reason.kind === "loss_unknown") {
    return { id: GATE_REASON_LABEL[reason.kind] };
  }
  return { id: EXTRA_REASON_LABEL[reason.kind] };
}

/** The largest two units of a wait, e.g. [2, "hour"], [5, "minute"]; seconds only under a minute. */
export function waitParts(seconds: number): Array<[number, "day" | "hour" | "minute" | "second"]> {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return [[total, "second"]];
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const parts: Array<[number, "day" | "hour" | "minute"]> = [];
  if (days) parts.push([days, "day"]);
  if (hours) parts.push([hours, "hour"]);
  if (minutes) parts.push([minutes, "minute"]);
  return parts.slice(0, 2);
}

/** One unit of a wait as an ICU plural. @i18n-keys */
const WAIT_UNIT_LABEL = {
  day: "{count, plural, one {# day} other {# days}}",
  hour: "{count, plural, one {# hour} other {# hours}}",
  minute: "{count, plural, one {# minute} other {# minutes}}",
  second: "{count, plural, one {# second} other {# seconds}}",
} as const;

/** The statuses whose meaning the steps do not say themselves: they keep the explaining sentences (#4126). */
const EXPLAINED_STATUS: ReadonlySet<CtemCaseGateStatus> = new Set(["waiting", "expired", "cancelled"]);

/** What happens next when no later event is recorded yet, by chip; null when the Then step says it. @i18n-keys */
const GATE_CHIP_NEXT = {
  waiting: "Answer the decision to let the case go on.",
  expired: "Nothing ran from this decision.",
  cancelled: "Nothing ran from this decision.",
} as const satisfies Partial<Record<GateChip, string>>;

/**
 * One fact of a case record's Details: its icon and label, then its value, on one line. The one detail row of the
 * CTEM case gate records (#5132 UX r1 B1): a card never draws a page-local term row.
 */
function CaseDetailField({ label, icon, children, testId }: { label: string; icon: IconName; children: React.ReactNode; testId: string }) {
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1" data-testid={testId}>
      <dt className="flex items-center gap-1.5 text-default-secondary" data-icon={icon}>
        <CaseIcon name={icon} />
        {label}
      </dt>
      <dd className="flex min-w-0 flex-wrap items-center gap-1.5 break-words">{children}</dd>
    </div>
  );
}

/**
 * The one date format of the case page (#4805): "11 Dec, 06:21" in the viewer's time zone, the year only when it
 * is not the current one.
 */
export function caseDateOptions(iso: string, now: Date = new Date()): Intl.DateTimeFormatOptions {
  const year = new Date(iso).getFullYear();
  return { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", ...(year === now.getFullYear() ? {} : { year: "numeric" }) };
}

/**
 * The decision record of one gate as one decision line (#4805): the outcome chip, who decided what in one
 * sentence, the date and a small link to the decision; the quoted comment under it. Who asked, of whom, when, the
 * wait, the channel and what ran next sit behind "Details", closed by default: the History keeps the full record.
 */
export function GateDecisionRecord({
  record,
  title,
  byLabel,
  applying = null,
  held = false,
  optionLabel: givenOptionLabel = null,
  testId = "ctem-gate-record",
}: {
  record: CtemCaseGateRecord;
  /** The chosen option's label when the section knows it better than the record (the case note's options). */
  optionLabel?: string | null;
  /**
   * Answered on this page and not yet applied by the loop (#2746): its phase. No wait, deadline or waiting
   * sentence; the chip reads "Being applied" (applying, timeout) or "Not applied" (failed run).
   */
  applying?: GateApplyingPhase | null;
  /**
   * Its answer is recorded, not applied (#6580): the card says why. The chip reads "Answer recorded", with no
   * recipient, wait or deadline, and no line asks for an answer.
   */
  held?: boolean;
  /** The gate's own title when the record stands alone or shares its card; a card with one gate already titles it. */
  title?: string;
  /** Who answered when the record does not name them (gateAnswererName, or the analyst's mark in OpenCTI). */
  byLabel?: string | null;
  testId?: string;
}) {
  const { t_i18n, t_text, intl } = useFormatter();
  const openDecision = useOpenCaseDecision();
  const when = (at: string | null) => (at ? intl.formatDate(at, caseDateOptions(at)) : null);
  const status = record.status;
  const chip = gateChipOf(record);
  const answered = status === "answered";
  const passed = status === "passed_automatically";
  const waiting = status === "waiting";
  const stillWaits = waiting && !applying && !held;
  const reason = passed ? gateRecordReason(record.reason) : null;
  // Their directory name, else what the card knows (the History actor, the analyst's mark), else "A person": never the raw id.
  const decidedBy = record.answered_by?.name || byLabel || t_i18n("A person");
  // Answered and still being applied (#7396): who answered and when stand beside the chip. An answer given on a
  // person's behalf names who acted, never the person alone.
  const answerApplying = waiting && !!applying && !!record.answered_at;
  const actedBy = record.acted_by ? record.acted_by.name || t_i18n("an agent") : null;
  const answeredLine =
    actedBy && record.answered_by?.name
      ? t_i18n("Answered by {actor} on behalf of {name}", { actor: actedBy, name: record.answered_by.name })
      : t_i18n("Answered by {name}", { name: actedBy ?? decidedBy });
  const recipient = (who: CtemCaseGateRecipient | null) =>
    who ? who.name || t_i18n(RECIPIENT_LABEL[who.type as keyof typeof RECIPIENT_LABEL] ?? RECIPIENT_LABEL.user) : null;
  const wait =
    record.wait_seconds != null
      ? waitParts(record.wait_seconds)
          .map(([value, unit]) => t_i18n(WAIT_UNIT_LABEL[unit], { count: value }))
          .join(" ")
      : null;
  const surface = record.surface ? t_i18n(GATE_SURFACE_LABEL[record.surface] ?? "XTM One") : null;
  const askedOf = recipient(record.asked_of);
  const optionLabel = gateOptionLabel(record.option) ?? givenOptionLabel;
  // Answered in the person's own words: quoted, never shown as an option (#4126).
  const freeText = answered ? freeTextAnswer(record.option?.key) : null;
  const comment = answered ? (freeText ?? record.comment) : null;
  const freeTextComment = !!freeText && !!record.comment && record.comment !== freeText ? record.comment : null;
  const optionText =
    answered && record.option && !freeText
      ? optionLabel
        ? t_text(optionLabel)
        : t_i18n("Option {option}", { option: record.option.key })
      : null;
  // The time of the status itself: answered, passed, or the deadline an expired gate ran out at.
  // A cancelled gate dates its withdrawal (UX round 1 on #4838, B2), as every other phase line dates its status.
  const statusAt = answered || answerApplying
    ? record.answered_at
    : passed
      ? record.passed_at
      : status === "expired"
        ? record.deadline
        : status === "cancelled"
          ? (record.cancelled_at ?? null)
          : null;
  const next = record.next;
  const nextGate = next?.kind === "gate" && next.from ? next.from : null;
  // A compliance deadline at risk names its requirement, status and deadline, as the History does (UX round 4 on #3981, B1).
  const nextRisk = next ? pqcDeadlineRiskOf(next) : null;
  const nextState = next?.kind === "state" && next.to && next.to in CASE_STATE_LABEL ? (next.to as CtemCaseState) : null;
  // A next step with nothing to say (a ticket event with no status, a bare kind) is not drawn (#4805).
  const nextWords = next ? (nextGate || nextRisk || nextState || next.headline || (next.kind !== "ticket" && caseEventLabel(next))) : null;
  // A waiting gate with no decision filed has nothing to answer (#1954): the card's own line says what resumes it.
  const nextSentence =
    waiting && record.decision_filed === false ? null : (GATE_CHIP_NEXT as Partial<Record<GateChip, string>>)[chip];
  const explained = !((applying || held) && waiting) && EXPLAINED_STATUS.has(status);

  // The decision line in words: who chose what, why it passed, of whom it waits, or what the outcome means.
  const summary: React.ReactNode = answered
    ? freeText
      ? t_i18n("{name} answered in their own words", { name: decidedBy })
      : optionText
        ? intl.formatMessage(
            { id: "{name} chose {option}", defaultMessage: "{name} chose {option}" },
            { name: decidedBy, option: <strong className="font-medium" key="option" data-testid={`${testId}-option`}>{optionText}</strong> },
          )
        : t_i18n("Answered by {name}", { name: decidedBy })
    : passed
      ? reason
        ? t_i18n(reason.id, reason.values)
        : t_i18n(GATE_CHIP_MEANING.passed_automatically)
      : explained && !waiting
        ? t_i18n(GATE_CHIP_MEANING[chip])
        : answerApplying
          ? answeredLine
          : null;
  const waitingParts = stillWaits
    ? [
        askedOf ? { key: "asked-of", text: t_i18n("Asked of {who}", { who: askedOf }) } : null,
        wait ? { key: "wait", text: t_i18n("Waiting {wait}", { wait }) } : null,
        record.deadline ? { key: "deadline", text: t_i18n("Deadline {date}", { date: when(record.deadline) ?? "" }) } : null,
      ].filter((part): part is { key: string; text: string } => part !== null)
    : [];

  // On the case page the decision opens in a dialog over the case (#3021); elsewhere it links to the Work items screen.
  const workItemId = waiting ? null : record.work_item_id;
  const linkIcon = openDecision ? CASE_FACT_ICON.decisionInPlace : CASE_FACT_ICON.decision;
  const decisionLink = workItemId ? (
    <span className="inline-flex items-center gap-1" data-testid={`${testId}-decision`} data-icon={linkIcon}>
      <Link asChild className={IN_APP_LINK_CLASS}>
        {openDecision ? (
          <button type="button" className="inline-flex cursor-pointer items-center gap-1" aria-label={t_i18n("Open the decision")} onClick={() => openDecision(workItemId)}>
            <CaseIcon name={linkIcon} />
            {t_i18n("Open")}
          </button>
        ) : (
          <RouterLink to={workItemPath(workItemId)} className="inline-flex items-center gap-1" aria-label={t_i18n("Open the decision")}>
            <CaseIcon name={linkIcon} />
            {t_i18n("Open")}
          </RouterLink>
        )}
      </Link>
    </span>
  ) : null;

  const facts: React.ReactNode[] = [];
  if (!passed && record.asked_by_agent) {
    facts.push(
      <CaseDetailField key="asked-by" label={t_i18n("Asked by")} icon={CASE_FACT_ICON.agent} testId={`${testId}-asked-by`}>
        <CaseFactChip icon={CASE_FACT_ICON.agent} tone="blue" to={`/agents/${record.asked_by_agent.id}`}>
          {record.asked_by_agent.name || t_i18n("Agent")}
        </CaseFactChip>
      </CaseDetailField>,
    );
  }
  if (!passed && !stillWaits && askedOf) {
    facts.push(
      <CaseDetailField key="asked-of" label={t_i18n("Asked of")} icon={actorIcon(record.asked_of?.type)} testId={`${testId}-asked-of`}>
        {askedOf}
      </CaseDetailField>,
    );
  }
  if (!passed && record.asked_at) {
    facts.push(
      <CaseDetailField key="asked-at" label={t_i18n("Asked at")} icon={CASE_FACT_ICON.deadline} testId={`${testId}-asked-at`}>
        {when(record.asked_at)}
      </CaseDetailField>,
    );
  }
  if (!waiting && wait) {
    facts.push(
      <CaseDetailField key="wait" label={t_i18n("Waited")} icon={CASE_FACT_ICON.wait} testId={`${testId}-wait`}>
        {wait}
      </CaseDetailField>,
    );
  }
  if (answered && surface) {
    facts.push(
      <CaseDetailField key="surface" label={t_i18n("Answered from")} icon={CASE_FACT_ICON.channel} testId={`${testId}-surface`}>
        {surface}
      </CaseDetailField>,
    );
  }
  if (next && nextWords) {
    facts.push(
      <CaseDetailField key="next" label={t_i18n("Next step")} icon={CASE_FACT_ICON.next} testId={`${testId}-next`}>
        {/* The words the History draws for the event, never its raw kind. */}
        <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          {nextGate ? (
            <span className="min-w-0">{t_i18n(GATE_LABEL[nextGate] ?? "Gate")}</span>
          ) : nextRisk ? (
            // A past compliance deadline is overdue, never "at risk" (UX round 5 on #3981, B1).
            <span className="min-w-0">{t_i18n(PQC_DEADLINE_RISK_LABELS[nextRisk.status])}</span>
          ) : (
            <span className="min-w-0">{t_i18n(caseEventLabel(next) ?? "Case updated")}</span>
          )}
          {nextRisk && (
            <span className="min-w-0 text-default-secondary" data-testid={`${testId}-next-risk`}>
              {pqcDeadlineRiskText(nextRisk, t_i18n, (iso) => intl.formatDate(iso, { dateStyle: "medium", timeZone: "UTC" }))}
            </span>
          )}
          {nextState && <CaseStateChip state={nextState} />}
          {nextGate && isGateOutcome(next.to) && <span className="font-medium">{t_i18n(GATE_OUTCOME_LABEL[next.to])}</span>}
          {next.headline && <span className="min-w-0 break-words text-default-secondary">{setApartNoteText(next, t_i18n) ?? next.headline}</span>}
          <span className="whitespace-nowrap text-default-secondary">{when(next.at)}</span>
        </span>
      </CaseDetailField>,
    );
  }
  // Details hold the record's own facts only, never the options a decided gate did not pick. A decided gate is the
  // one-line "Decision taken" tile (#5346): no Details, no explaining sentence; the History dialog keeps the record.
  const decided = !waiting;
  const hasDetails = !decided && facts.length > 0;

  return (
    <div className="flex min-w-0 flex-col gap-1.5" data-testid={testId} data-status={status} data-chip={chip}>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1" data-testid={`${testId}-line`}>
        {title && <span className="font-medium">{title}</span>}
        {applying && waiting ? (
          // The same phase as the notice under it (UX round 1 on #2757, B1); an in-progress glyph, static, in the
          // tone no final gate chip uses (B3): yellow is the waiting chip's alone.
          applying === "failed" ? (
            <ToneBadge tone="red" icon={<CaseIcon name="circle-alert" />} data-testid={`${testId}-status`} data-phase="failed">
              {t_i18n("Not applied")}
            </ToneBadge>
          ) : (
            <ToneBadge tone="yellow" icon={<CaseIcon name="loader-circle" />} data-testid={`${testId}-status`} data-phase={applying}>
              {t_i18n("Being applied")}
            </ToneBadge>
          )
        ) : held && waiting ? (
          <ToneBadge tone="neutral" icon={<CaseIcon name={GATE_CHIP_ICON.answered} />} data-testid={`${testId}-status`} data-phase="held">
            {t_i18n("Answer recorded")}
          </ToneBadge>
        ) : (
          <ToneBadge tone={GATE_CHIP_TONE[chip]} icon={<CaseIcon name={GATE_CHIP_ICON[chip]} />} data-testid={`${testId}-status`}>
            {DECIDED_CHIP.has(chip) ? t_i18n("Decision taken") : t_i18n(GATE_CHIP_LABEL[chip])}
          </ToneBadge>
        )}
        {summary && (
          <span className="min-w-0 break-words" data-testid={answered || answerApplying ? `${testId}-by` : passed ? `${testId}-reason` : `${testId}-meaning`}>
            {summary}
          </span>
        )}
        {waitingParts.map((part, index) => (
          <span key={part.key} className="text-default-secondary" data-testid={`${testId}-${part.key}`}>
            {index > 0 && <span aria-hidden className="mr-2">·</span>}
            {part.text}
          </span>
        ))}
        {(statusAt || decisionLink) && (
          <span className="ml-auto flex items-center gap-3 whitespace-nowrap text-default-secondary">
            {statusAt && <span data-testid={`${testId}-at`}>{when(statusAt)}</span>}
            {decisionLink}
          </span>
        )}
      </div>
      {comment && (!decided || freeText) && (
        <blockquote className="whitespace-pre-line border-l-2 border-elevation-subtle pl-2 italic" data-testid={`${testId}-comment`}>
          {comment}
        </blockquote>
      )}
      {freeTextComment && !decided && (
        <blockquote className="whitespace-pre-line border-l-2 border-elevation-subtle pl-2 italic" data-testid={`${testId}-extra-comment`}>
          {freeTextComment}
        </blockquote>
      )}
      {/* Being applied, the waiting sentences are no longer true (#2746); a decided or passed gate reads from its line (#4126). */}
      {explained && waiting && (
        <div className="flex min-w-0 flex-col gap-0.5 text-default-secondary" data-testid={`${testId}-explain`}>
          {waiting && <p data-testid={`${testId}-meaning`}>{t_i18n(GATE_CHIP_MEANING[chip])}</p>}
          {nextSentence && <p data-testid={`${testId}-what-next`}>{t_i18n(nextSentence)}</p>}
        </div>
      )}
      {hasDetails && (
        <CaseDetailsDisclosure toggleTestId={`${testId}-details-toggle`} panelTestId={`${testId}-details`}>
          <dl className="flex min-w-0 flex-col gap-1">{facts}</dl>
        </CaseDetailsDisclosure>
      )}
    </div>
  );
}
