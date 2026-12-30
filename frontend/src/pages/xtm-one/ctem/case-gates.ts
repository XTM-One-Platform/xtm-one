// SPDX-License-Identifier: Apache-2.0

/**
 * The loop gates of a case in words (CTEM-17-UI): the `gate` events the case
 * history holds (CTEM-34, `threat_package.record_gate`: `from` the catalog key,
 * `to` the outcome, `reason` what let it run or who answered, `evidence` the
 * option chosen), and the remediation decision read from them. Pure: the case
 * page and Act now draw these, nothing here reads the network.
 */
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";

/** The remediation decision gate (gate B, `remediation_decision.GATE_KEY`). */
export const REMEDIATION_GATE = "ctem.remediation.decision";

/** The work item a waiting remediation decision opens (`ctem_cases._park`). */
export function remediationDecisionKey(caseId: string): string {
  return `ctem:remediation:${caseId}`;
}

/** The prefix of every waiting remediation decision, for one read across cases. */
export const REMEDIATION_DECISION_PREFIX = "ctem:remediation:";

/** The case id a remediation decision key names, or null. */
export function caseIdOfDecisionKey(key: string | null | undefined): string | null {
  if (!key || !key.startsWith(REMEDIATION_DECISION_PREFIX)) return null;
  return key.slice(REMEDIATION_DECISION_PREFIX.length) || null;
}

/** The close at scoping of a case proven not relevant (#2798, `builtin_fleet_docs.CTEM_SCOPING_GATE`). */
export const SCOPING_GATE = "ctem.scoping.not_relevant";

/** The end-of-loop close on proof without a passing re-test. */
export const CLOSE_WITHOUT_RETEST_GATE = "ctem.close_without_retest";

/** The acceptance of a residual risk beyond the policy cap, which closes the case as accepted. */
export const ACCEPT_RISK_GATE = "ctem.accept_risk";

/**
 * The CTEM gates in plain words, the catalog's own actions (`builtin_fleet_docs._ctem_gates`), except the
 * validation: a case is validated by hand when OpenAEV is not connected, so its step names no module (#7339). @i18n-keys
 */
const GATE_LABELS = {
  "ctem.scoping.not_relevant": "Close at scoping as not relevant",
  "ctem.validation.non_readonly": "Validate: test the threat with a scenario or by hand",
  "ctem.analyst_review": "Review: an analyst checks the threat package",
  "ctem.remediation.decision": "Decide: choose the remediation option",
  "ctem.mobilize": "Mobilize: create the tickets, notify the owners, hand over the prepared change",
  "ctem.production_change": "Apply a change on production through an integration",
  "ctem.accept_risk": "Accept a residual risk beyond the policy cap",
  "ctem.close_without_retest": "Close a case without a passing re-test",
} as const;

export const GATE_LABEL: Readonly<Record<string, string>> = GATE_LABELS;

/**
 * The short name of a gate where its card already says the phase and it shares the card with another gate
 * (Mobilization, Re-test and closure, #4805): a name, never a sentence. @i18n-keys
 */
const GATE_SHORT_LABELS = {
  "ctem.mobilize": "Mobilize",
  "ctem.production_change": "Production change",
  "ctem.accept_risk": "Accept risk",
  "ctem.close_without_retest": "Close without re-test",
} as const;

export const GATE_SHORT_LABEL: Readonly<Record<string, string>> = GATE_SHORT_LABELS;

/** `cancelled`: the wait ended with no answer, its decision withdrawn or the case closed (#4777). */
export type GateOutcome = "passed_automatically" | "waited" | "answered" | "cancelled";

/** What happened at a gate, in words. @i18n-keys */
export const GATE_OUTCOME_LABEL = {
  passed_automatically: "Passed automatically",
  waited: "Waited for a person",
  answered: "Answered by a person",
  cancelled: "Cancelled",
} as const satisfies Record<GateOutcome, string>;

/**
 * The status a gate card shows: the newest gate of a card is live, so a gate that waits reads
 * in the present ("Waiting for a person"), while History rows keep GATE_OUTCOME_LABEL, a past
 * event (#1539, UX round 1 on #1541 B1). @i18n-keys
 */
export const GATE_CARD_STATUS_LABEL = {
  passed_automatically: "Passed automatically",
  waited: "Waiting for a person",
  answered: "Answered by a person",
  cancelled: "Cancelled",
} as const satisfies Record<GateOutcome, string>;

export function isGateOutcome(value: string | null | undefined): value is GateOutcome {
  return value === "passed_automatically" || value === "waited" || value === "answered" || value === "cancelled";
}

/**
 * The detail of a gate row of the History (Table and Timeline): the gate in words alone. A gate
 * that ended with no answer names its outcome in the Autonomy chip, "Cancelled" with the ban
 * icon, where every sibling gate row shows its own (#4777, UX round 2 on #4813, B1): a suffix
 * on this text was cut by the truncated Action cell. Empty for a gate with no key.
 */
export function gateRowDetail(e: Pick<CtemCaseEvent, "from">, t_i18n: (id: string) => string): string {
  if (!e.from) return "";
  return t_i18n(GATE_LABEL[e.from] ?? e.from);
}

/** A user id as the case history stores it (a gate answered by a person names them by id). */
export function isUserId(value: string | null | undefined): value is string {
  return !!value && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
}

/** Why a gate ran or waited, in words: the kinds of reason the backend writes. @i18n-keys */
export const GATE_REASON_LABEL = {
  runbook: "Pre-approved runbook {runbook}",
  within_threshold: "Within the approval threshold",
  above_threshold: "Above the approval threshold",
  loss_unknown: "Expected loss unknown, an approval threshold is set",
  fleet_runs: "The fleet runs this gate without a person",
  fleet_waits: "The fleet makes this gate wait for a person",
} as const;

export type GateReason = { kind: keyof typeof GATE_REASON_LABEL; runbook?: string };

/**
 * The kind of reason a `gate` event carries (`remediation_decision.decide`,
 * `record_gate` by: the level or pin, or a person), so the screen renders it
 * with translated words and never prints the backend text. A person (answered)
 * is not a reason: the caller names them. Unknown text gives null: no line.
 */
export function gateReason(reason: string | null | undefined, outcome: string | null | undefined): GateReason | null {
  const text = (reason ?? "").trim();
  if (!text || outcome === "answered") return null;
  const runbook = /pre-approved runbook (.+?)(?: \([^()]*\))?$/i.exec(text);
  if (runbook) return { kind: "runbook", runbook: runbook[1].trim() };
  if (/within the approval threshold/i.test(text)) return { kind: "within_threshold" };
  if (/above the approval threshold/i.test(text)) return { kind: "above_threshold" };
  if (/expected loss is unknown/i.test(text)) return { kind: "loss_unknown" };
  if (outcome === "passed_automatically") return { kind: "fleet_runs" };
  if (outcome === "waited") return { kind: "fleet_waits" };
  return null;
}

/** The facts of an option line, in words. @i18n-keys */
export const OPTION_FACT_LABEL = {
  accepted_until: "Expires on",
  residual_risk: "Residual risk",
  time_to_apply: "Time to apply",
  runbook: "Pre-approved runbook",
  how: "How",
  not_priced: "Not priced",
  preconditions: "Before applying",
} as const;

/** The facts of an option line that are a flag, not a value: drawn as a chip. @i18n-keys */
export const OPTION_FLAG_LABEL = {
  tenant_wide: "Applies beyond this case",
  irreversible: "Not undone by reopening the case",
} as const;

type OptionFact =
  | { kind: keyof typeof OPTION_FACT_LABEL; value: string }
  | { kind: keyof typeof OPTION_FLAG_LABEL; value: null };
export type RemediationOptionLine = { key: string; label: string; facts: OptionFact[] };

/** The heads `option_effect` (backend ctem_remediation_decision) writes, without figures. */
const FACT_PREFIX: ReadonlyArray<[keyof typeof OPTION_FACT_LABEL, string]> = [
  ["accepted_until", "accepted until "],
  ["accepted_until", "accepted with "],
  ["residual_risk", "residual risk: "],
  // A note written before #4793.
  ["residual_risk", "residual risk "],
  ["time_to_apply", "time to apply "],
  ["runbook", "pre-approved runbook "],
  ["how", "how: "],
  ["not_priced", "not priced: "],
  ["preconditions", "before applying: "],
];

const FLAG_TEXT: ReadonlyArray<[keyof typeof OPTION_FLAG_LABEL, string]> = [
  ["tenant_wide", "applies beyond this case"],
  ["irreversible", "not undone by reopening the case"],
];

/**
 * The facts of an option's effect, or null when it does not open with a known head. A
 * part that opens with no known head belongs to the fact before it: a residual risk or a
 * not-priced reason the agent wrote with its own "; " stays one fact (#4126).
 */
function parseFacts(text: string): OptionFact[] | null {
  // "no figures given" on the notes written before #7339.
  if (text === "no details given" || text === "no figures given") return [];
  const facts: OptionFact[] = [];
  for (const part of text.split("; ")) {
    const flag = FLAG_TEXT.find(([, words]) => part.trim().toLowerCase() === words);
    if (flag) {
      facts.push({ kind: flag[0], value: null });
      continue;
    }
    const found = FACT_PREFIX.find(([, prefix]) => part.startsWith(prefix));
    if (found) {
      facts.push({ kind: found[0], value: part.slice(found[1].length).trim() });
      continue;
    }
    const last = facts[facts.length - 1];
    if (!last || last.value === null) return null;
    facts[facts.length - 1] = { kind: last.kind, value: `${last.value}; ${part.trim()}` };
  }
  return facts;
}

/**
 * The free-text answer of a gate, recorded as the option `free text: <words>` by the
 * tools that write a gate answer: its words, else null (#4126). Never shown as an option.
 */
export function freeTextAnswer(optionKey: string | null | undefined): string | null {
  const found = /^\s*free[ _-]?text\s*:\s*([\s\S]*)$/i.exec(optionKey ?? "");
  return found ? found[1].trim() || null : null;
}

/**
 * One option line of the note (`<key>. <label>: <facts>`, the facts written by
 * `option_effect` without figures) as its key, the label the agent typed and
 * the facts by kind, so the screen labels them in the reader's language. A
 * line that does not read so keeps its text as the label, with no fact.
 */
export function parseRemediationOption(line: string): RemediationOptionLine {
  // The markdown bullet of #4361 (`- **<label>:** <facts>`): the label alone, no key.
  const bullet = /^- \*\*(.+?):\*\*\s*(.*)$/.exec(line);
  if (bullet) return { key: "", label: bullet[1].trim(), facts: parseFacts(bullet[2].trim()) ?? [] };
  const head = /^([^.\s]{1,40})\. (.*)$/.exec(line);
  if (!head) return { key: "", label: line, facts: [] };
  const [, key, rest] = head;
  let at = rest.lastIndexOf(": ");
  while (at > 0) {
    const facts = parseFacts(rest.slice(at + 2));
    if (facts) return { key, label: rest.slice(0, at), facts };
    at = rest.lastIndexOf(": ", at - 1);
  }
  return { key, label: rest, facts: [] };
}

/** The newest `gate` event of one gate key, or null (history order is not assumed). */
export function latestGate(history: readonly CtemCaseEvent[], key: string): CtemCaseEvent | null {
  let found: CtemCaseEvent | null = null;
  let foundAt = Number.NEGATIVE_INFINITY;
  history.forEach((e) => {
    if (e.kind !== "gate" || e.from !== key || !isGateOutcome(e.to)) return;
    const at = e.at ? Date.parse(e.at) : Number.NaN;
    // Undated events rank by their place, after every dated one.
    const rank = Number.isNaN(at) ? Number.NEGATIVE_INFINITY : at;
    // At an equal time the later row wins: the history lists in write order.
    if (found === null || rank >= foundAt) {
      found = e;
      foundAt = rank;
    }
  });
  return found;
}

/** The opening words of a remediation outcome note: the markdown one (#4361) and the older plain one. */
const REMEDIATION_NOTE = /^(\*\*)?Remediation (option|decided|decision waits)/;

/** The newest remediation outcome note of the history, or null. */
function remediationNote(history: readonly CtemCaseEvent[]): string | null {
  let best: CtemCaseEvent | null = null;
  let bestAt = Number.NEGATIVE_INFINITY;
  for (const e of history) {
    if (e.kind !== "note" || !e.reason || !REMEDIATION_NOTE.test(e.reason)) continue;
    const at = e.at ? Date.parse(e.at) : Number.NaN;
    const rank = Number.isNaN(at) ? Number.NEGATIVE_INFINITY : at;
    if (best === null || rank >= bestAt) {
      best = e;
      bestAt = rank;
    }
  }
  return best?.reason ?? null;
}

/**
 * The option lines of the newest remediation note (`outcome_note`: a head, then
 * one line per option, never a figure), so every viewer reads the same options
 * whatever their OpenCRQ access. The markdown note (#4361) lists them as bullets
 * after its headline, reason and preconditions; the older one as every line after
 * its head.
 */
export function remediationOptionLines(history: readonly CtemCaseEvent[]): string[] {
  const note = remediationNote(history);
  if (!note) return [];
  const lines = note.split("\n").map((line) => line.trim());
  if (note.startsWith("**")) return lines.filter((line) => line.startsWith("- "));
  return lines.slice(1).filter(Boolean);
}

/** The label of the option the newest markdown outcome note says was decided (#4361), else null. */
export function remediationDecidedLabel(history: readonly CtemCaseEvent[]): string | null {
  const found = /^\*\*Remediation decided: (.+?)\*\*/.exec(remediationNote(history) ?? "");
  return found ? found[1].trim() || null : null;
}
