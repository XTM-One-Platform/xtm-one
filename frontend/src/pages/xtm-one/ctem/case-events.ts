// SPDX-License-Identifier: Apache-2.0

/**
 * The words of a case history event by its kind, English, translated where
 * drawn: the History timeline of the case page and the "Next step" of a gate
 * decision record (#1518) read the same table, so one event reads the same
 * on both.
 */
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import { eventIssueLabel } from "./case-issue-label";
import { validationProviderName } from "./validation-provider";

export const CASE_EVENT_LABEL: Readonly<Record<string, string>> = {
  created: "Created the case",
  issue_added: "Added an issue",
  issue_closed: "Closed an issue",
  // The folded upgrade target moved (CTEM-11, #894; shown by #928).
  retargeted: "Changed the target version",
  state: "Changed the state to",
  owner: "Changed the owner",
  due: "Changed the due date",
  // The SLA followed the severity (#6869, `case_due.SLA_KIND`).
  sla: "Moved the SLA date",
  note: "Added a note",
  split: "Split an issue out",
  merged: "Merged cases",
  // The store writes `merge` (cases_store.merge_cases, S5c).
  merge: "Merged cases",
  // The loop (CTEM-03, #857; shown by CTEM-03-UI, #892).
  signal: "A signal joined the case",
  validation: "Recorded a validation",
  sla_breached: "Escalated: SLA breached",
  // The case sweep found the case waiting on nobody: no gate, no reminder, no activity (#1736).
  stalled: "Stalled: waiting on nobody",
  // A person or a supervising run asked the loop to run again, e.g. an approved re-scope (#4353).
  loop_requested: "Asked the loop to run again",
  // An accepted case's reason edited in a person's words, the previous one kept in evidence (#6126, `acceptedReasonFacts`).
  accepted_reason: "Edited the accepted reason",
  // A fixed version a person read where no connected source did (#7345).
  fixed_version: "Recorded the fixed version",
  // The signals of its cause that waited for a case, set aside with a close a person decided (#7548).
  signals_set_aside: "Set aside the waiting signals of the same cause",
  // A post-quantum compliance deadline the case covers is at risk or passed (#3975).
  deadline_risk: "Compliance deadline at risk",
  // How the CVE would be exploited, read from OpenCRQ by triage (CTEM-24-UI, #936).
  exploitation: "Recorded how it would be exploited",
  // The attack-path reach of the affected asset, read from OpenCRQ by triage (CTEM-23-UI, #1289).
  attack_path: "Recorded the attack path",
  // An OpenAEV result a case waits on arrived (CTEM-15, #918; shown by CTEM-15-UI, #956).
  source_event: "OpenAEV result received",
  // The case ticket (CTEM-19, #917; shown by CTEM-19-UI, #1032): created, or its status moved.
  ticket: "Ticket status",
  // The ticket reached done and the sync asked for the re-test (CTEM-19-UI, #1032).
  retest_requested: "Re-test started: the ticket is done",
  // A loop gate of the fleet's catalog (CTEM-34, #975; shown by CTEM-17-UI).
  gate: "Gate",
  // The OpenCRQ treatment plan of the remediation decision (CTEM-18-UI, #1068).
  treatment_plan: "Attached the treatment plan",
  // The expected loss priced, planned or re-priced in OpenCRQ (#3068).
  risk: "Recorded the expected loss",
  // The OpenCTI Grouping and coverage of the review step (CTEM-16-UI, #1115).
  threat_package: "Drafted the threat package",
  // The OpenAEV scenario of the validation and its playability (#2468).
  scenario: "Recorded the validation scenario",
  // A fix applied through a bound integration under ctem.production_change (#2061).
  applied_change: "Applied a change through an integration",
  // The data context of a post-quantum case: suggested from data labels, or confirmed by the owner (#3879).
  data_context: "Recorded the data context",
  // A fact scoping could not read, asked instead of a close (#2798).
  evidence_request: "Asked for evidence",
};

/** The words of an evidence request's status (#2798); `closed`: the platform closed the case first (#4352). @i18n-keys */
const EVIDENCE_REQUEST_STATUS_LABELS = {
  open: "Evidence requested",
  answered: "Evidence received",
  closed: "Evidence request closed",
} as const;

export const EVIDENCE_REQUEST_STATUS_LABEL: Readonly<Record<string, string>> = EVIDENCE_REQUEST_STATUS_LABELS;

/**
 * The evidence the store writes on a request a platform close made obsolete
 * (`cases_store.OBSOLETE_EVIDENCE_REQUEST`, #3560): never a fact to show as written.
 */
export const OBSOLETE_EVIDENCE_REQUEST = "obsolete: case closed by the platform";

/** What an `evidence_request` event does (#4352): asks, receives the evidence, or closes the request unanswered. */
export type EvidenceRequestStep = "open" | "answered" | "closed";

type EventWords = { kind: string | null; to?: string | null; evidence?: string | null };

/** The step of an `evidence_request` event, null for any other kind: an `answered` with the obsolete evidence is a close. */
export function evidenceRequestStep(event: EventWords): EvidenceRequestStep | null {
  if (event.kind !== "evidence_request") return null;
  if (event.to !== "answered") return "open";
  return (event.evidence ?? "").trim().toLowerCase() === OBSOLETE_EVIDENCE_REQUEST ? "closed" : "answered";
}

/** The History words of each evidence request step (#4352): a closed request never reads "Asked for evidence". @i18n-keys */
const EVIDENCE_REQUEST_EVENT_LABELS = {
  open: "Asked for evidence",
  answered: "Evidence received",
  closed: "Evidence request closed",
} as const satisfies Record<EvidenceRequestStep, string>;

/**
 * The History words of a signal the case held without taking it in, by the `to` of its event
 * (`ctem_cases.SIGNAL_HELD_*`, #6714): it stays on the watchlist and joined nothing. @i18n-keys
 */
const HELD_SIGNAL_LABELS = {
  held_closed: "Seen again, the case stays closed",
  held_accepted: "Seen again, the risk stays accepted",
} as const;
const HELD_SIGNAL_LABEL: Readonly<Record<string, string>> = HELD_SIGNAL_LABELS;

/** The words of a held signal's event, null for a signal that joined the case and for any other kind (#6714). */
export function heldSignalLabel(event: Pick<EventWords, "kind" | "to">): string | null {
  return (event.kind === "signal" && event.to && HELD_SIGNAL_LABEL[event.to]) || null;
}

/** The `to` of a `source_event` written when a re-test launched from the case ends (`retest.RUN_FINISHED`, #6849). */
const RETEST_FINISHED = "validation_run_finished";

/** The words of that event: the platform that answered is any validation platform, named beside them. @i18n-keys */
const RETEST_EVENT_LABELS = { finished: "Re-test result received" } as const;

/** Whether an event is the end of a re-test launched from the case (#6849). */
export function isRetestFinished(event: Pick<EventWords, "kind" | "to">): boolean {
  return event.kind === "source_event" && event.to === RETEST_FINISHED;
}

/** The name of the platform whose re-test ended (its evidence is `provider:run`), null for any other event (#6849). */
export function retestPlatform(event: EventWords): string | null {
  return isRetestFinished(event) ? validationProviderName((event.evidence ?? "").split(":", 1)[0]) || null : null;
}

/** The words of a check a person asked for and of what it read (#7377), by the event's `to`. @i18n-keys */
const CASE_CHECK_LABELS = {
  check: "Asked for a check of the case",
  source_read: "Read the control at its source",
  read: "Recorded what the check read",
  failed: "The check failed",
} as const;

function caseCheckLabel(event: Pick<EventWords, "kind" | "to">): string | null {
  if (event.kind === "loop_requested") return event.to === "check" ? CASE_CHECK_LABELS.check : null;
  if (event.kind !== "case_check") return null;
  return event.to === "source_read" || event.to === "failed" ? CASE_CHECK_LABELS[event.to] : CASE_CHECK_LABELS.read;
}

/**
 * The words of an event, untranslated: its kind's label, an evidence request by its step
 * (#4352), a held signal by what the case kept (#6714). Null for a kind with no words; the caller says "Changed the case".
 */
export function caseEventLabel(event: EventWords): string | null {
  const step = evidenceRequestStep(event);
  if (step) return EVIDENCE_REQUEST_EVENT_LABELS[step];
  if (isRetestFinished(event)) return RETEST_EVENT_LABELS.finished;
  return caseCheckLabel(event) ?? heldSignalLabel(event) ?? ((event.kind && CASE_EVENT_LABEL[event.kind]) || null);
}

/**
 * The facts of an `accepted_reason` event (#6126), translated: the previous words and, when an agent
 * relayed the new ones, that agent by name. The store writes them as JSON `{previous, relayed_by}` so
 * they render through the catalog, never a stored English sentence or a raw id (UX round 1 on #6132, B2).
 * Null for any other kind or an unreadable evidence.
 */
export function acceptedReasonFacts(event: CtemCaseEvent, t: Translate): string[] | null {
  if (event.kind !== "accepted_reason") return null;
  let value: unknown;
  try {
    value = JSON.parse(event.evidence ?? "");
  } catch {
    return null;
  }
  if (!value || typeof value !== "object") return null;
  const { previous, relayed_by } = value as { previous?: unknown; relayed_by?: unknown };
  const words = typeof previous === "string" ? previous.trim() : "";
  const facts = [words ? t("Previous reason: {reason}", { reason: words }) : t("No previous reason")];
  if (relayed_by) facts.push(t("Relayed by {agent}", { agent: event.relayed_by_name || t("an agent") }));
  return facts;
}

/** Whether an event's evidence is a record the platform keeps as JSON (ids and codes), not words to show (#6849). */
export function isRecordEvidence(evidence: string | null | undefined): boolean {
  const text = (evidence ?? "").trim();
  return text.startsWith("{") && text.endsWith("}");
}

/** The kinds of event about one case member: each names that member (#1936, #4352). */
const MEMBER_EVENT_KINDS: ReadonlySet<string> = new Set(["issue_added", "issue_closed", "split", "signal"]);

type Translate = (key: string, values?: Record<string, string | number>) => string;

/**
 * What an event is about, in words, after its label (#4352): a member event names its member
 * (the CVE, the signal's name, else "Signal: <path>"; never an id), an evidence request names
 * what it asked, and a request the platform closed says so. Null when nothing nameable remains.
 * `count` writes a figure: compact where it is drawn, exact in the tooltip, the dialog and the CSV.
 */
export function caseEventSubject(event: CtemCaseEvent, t: Translate, count: (value: number) => string): string | null {
  if (MEMBER_EVENT_KINDS.has(event.kind)) return eventIssueLabel(event, t);
  if (isRetestFinished(event)) return retestPlatform(event);
  // The product and the version a person recorded (#7345): the first one has no from -> to to say it.
  if (event.kind === "fixed_version") return [event.evidence, event.to].filter(Boolean).join(" ") || null;
  // How many signals the close set aside (#7548); none of them was on the case.
  if (event.kind === "signals_set_aside") {
    const signals = Number(event.to) || 0;
    return t("{count, plural, one {{shown} signal} other {{shown} signals}}", { count: signals, shown: count(signals) });
  }
  const step = evidenceRequestStep(event);
  if (step === "closed") return t("Case closed by the platform");
  if (step) return (event.reason ?? "").trim() || null;
  return null;
}

/** The reference of a validation a person recorded, from the evidence of its events: `manual:REF`, or `validation manual REF: RESULT` on the move it caused. */
export function personReference(event: Pick<CtemCaseEvent, "kind" | "evidence">): string | null {
  const evidence = (event.evidence ?? "").trim();
  if (event.kind === "validation") return (evidence.startsWith("manual:") && evidence.slice("manual:".length).trim()) || null;
  return event.kind === "state" ? (/^validation manual ([\s\S]+?)(?:: [a-z_]+)?$/.exec(evidence)?.[1] ?? null) : null;
}

/** The words of a validation's stored reason. @i18n-keys */
const VALIDATION_REASON = {
  noFix: "A passing test does not show that the fix is installed.",
} as const;

/**
 * What the platform's own reason says of a validation a person recorded, translated (#7345): the case it sent back,
 * with the reference given, or why a passing test closed nothing. Null for any other event.
 */
export function validationReasonText(event: Pick<CtemCaseEvent, "kind" | "reason">, t: Translate): string | null {
  const reason = (event.reason ?? "").trim();
  if (event.kind === "validation") return reason.includes("a passing test does not show that the fix is installed") ? t(VALIDATION_REASON.noFix) : null;
  const ref = event.kind === "state" ? /^re-test failed: validation manual ([\s\S]+?)(?:: failed)?$/.exec(reason)?.[1] : null;
  return ref ? t("Still exposed, reference {ref}", { ref }) : null;
}

/** Where the version of a `fixed_version` event was read, labelled (#7345): the store keeps it as the event's reason. Null for any other event. */
export function fixedVersionSource(event: Pick<CtemCaseEvent, "kind" | "reason">, t: Translate): string | null {
  const source = event.kind === "fixed_version" ? (event.reason ?? "").trim() : "";
  return source ? t("Read in: {source}", { source }) : null;
}

/** The stored reason of a set-apart note (`product_fix_repair.SET_APART_REASON`), its `to` the device names or `none` (#4331, #7056). */
const SET_APART_NOTE = "set apart #4331:";

/** The `to` of a set-apart note that names no device any more (`product_fix_repair.set_apart_note`). */
const SET_APART_NONE = "none";

/** The width the names are stored at (`case_events.COLUMN_MAX`): a list this long may be cut. */
const SET_APART_NAMES_MAX = 300;

/** The words of a set-apart note (#7056): the stored reason is a key, never words to show. @i18n-keys */
const SET_APART_WORDS = {
  named: "Set apart because the inventory lists no affected product on these devices",
  none: "No device is set apart any more",
} as const;

type SetApartEvent = { kind: string | null; to?: string | null; reason?: string | null; headline?: string | null };

/** What a set-apart note says, translated: its sentence, then the devices it names (null when none is set apart). Null for any other event. */
export function setApartNote(event: SetApartEvent, t: Translate): { sentence: string; names: string | null } | null {
  if (event.kind !== "note" || !(event.reason ?? event.headline ?? "").startsWith(SET_APART_NOTE)) return null;
  const names = (event.to ?? "").trim();
  if (!names || names === SET_APART_NONE) return { sentence: t(SET_APART_WORDS.none), names: null };
  return { sentence: t(SET_APART_WORDS.named), names: names.length >= SET_APART_NAMES_MAX ? `${names}\u2026` : names };
}

/** The same note as one text, for the History row, its search, its export and its dialog. */
export function setApartNoteText(event: SetApartEvent, t: Translate): string | null {
  const note = setApartNote(event, t);
  if (!note) return null;
  return note.names ? t("{label}: {detail}", { label: note.sentence, detail: note.names }) : note.sentence;
}
