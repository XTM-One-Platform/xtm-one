// SPDX-License-Identifier: Apache-2.0

/**
 * The actions of a case's Mobilize step (#2061), read from its history and its
 * tickets: each change applied through a bound integration under the gate
 * `ctem.production_change` (an `applied_change` event, backend
 * ctem_case_loop.record_applied_change) and each ticket the case holds. The
 * mode of the case says how its remediation is carried out: a ticket, an
 * applied change, or both.
 */
import type { CtemCaseDetectionRule, CtemCaseEvent, CtemCaseTicket } from "@/hooks/api/useCtemCasesApi";

/** The gates of the Mobilize step, in the order they are met. */
export const MOBILIZATION_GATES = ["ctem.mobilize", "ctem.production_change"] as const;

/** How a remediation is carried out (the coordinator output's `mode`). */
export type MobilizationMode = "ticket" | "applied_change" | "both";

/** The words of a mode, short and plain (13bis.10). @i18n-keys */
export const MOBILIZATION_MODE_LABEL = {
  ticket: "Ticket",
  applied_change: "Applied change",
  both: "Ticket and applied change",
} as const satisfies Record<MobilizationMode, string>;

/** The words of an applied change's kind (backend APPLIED_CHANGE_KINDS). @i18n-keys */
export const APPLIED_CHANGE_KIND_LABEL = {
  ioc_prevention: "Indicators blocked",
  detection_rule: "Detection rule deployed",
  configuration: "Configuration changed",
  control_restored: "Control restored",
} as const;

export type AppliedChangeKind = keyof typeof APPLIED_CHANGE_KIND_LABEL;

/** One change applied through an integration, as the case history stores it. */
export interface AppliedChange {
  at: string | null;
  integration: string;
  kind: AppliedChangeKind | null;
  pushed: string;
  ids: string[];
  rollback: string;
}

export function isAppliedChangeKind(value: string | null | undefined): value is AppliedChangeKind {
  return value != null && Object.prototype.hasOwnProperty.call(APPLIED_CHANGE_KIND_LABEL, value);
}

/**
 * The words that name an applied-change event's kind in the History Action text and its
 * CSV (UX round 1 on #2076, B1): rows of several changes are told apart by their kind,
 * as the sibling rows name their gate or signal. Null for another event or an unknown kind.
 */
export function appliedChangeKindLabel(event: Pick<CtemCaseEvent, "kind" | "to">): string | null {
  return event.kind === "applied_change" && isAppliedChangeKind(event.to) ? APPLIED_CHANGE_KIND_LABEL[event.to] : null;
}

/** The `{ids, rollback}` evidence of an applied change; a value that is not that JSON reads as empty. */
function parseEvidence(evidence: string | null): { ids: string[]; rollback: string } {
  if (!evidence) return { ids: [], rollback: "" };
  try {
    const parsed: unknown = JSON.parse(evidence);
    if (!parsed || typeof parsed !== "object") return { ids: [], rollback: "" };
    const record = parsed as { ids?: unknown; rollback?: unknown };
    const ids = Array.isArray(record.ids) ? record.ids.filter((id): id is string => typeof id === "string" && id.trim() !== "") : [];
    const rollback = typeof record.rollback === "string" ? record.rollback : "";
    return { ids, rollback };
  } catch {
    return { ids: [], rollback: "" };
  }
}

/**
 * The changes applied on a case, newest first. One push is one change (#5346): two events of the same kind naming
 * the same returned ids (the coordinator's record and the integration's own write) are one change, the newest kept
 * with what the older one adds.
 */
export function appliedChanges(history: readonly CtemCaseEvent[]): AppliedChange[] {
  const all = history
    .filter((e) => e.kind === "applied_change")
    .map((e) => {
      const { ids, rollback } = parseEvidence(e.evidence);
      return {
        at: e.at,
        integration: e.from ?? "",
        kind: isAppliedChangeKind(e.to) ? e.to : null,
        pushed: e.reason ?? "",
        ids,
        rollback,
      };
    })
    .sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""));
  const byPush = new Map<string, AppliedChange>();
  const out: AppliedChange[] = [];
  for (const change of all) {
    if (change.ids.length === 0) {
      out.push(change);
      continue;
    }
    const key = `${change.kind ?? ""}|${[...change.ids].sort().join(",")}`;
    const kept = byPush.get(key);
    if (!kept) {
      byPush.set(key, change);
      out.push(change);
    } else if (kept.pushed && change.pushed && !kept.pushed.includes(change.pushed)) {
      kept.pushed = `${kept.pushed}\n${change.pushed}`;
    } else if (!kept.pushed) {
      kept.pushed = change.pushed;
    }
  }
  return out;
}

/** The severities a push names for a rule. */
type RuleSeverity = "critical" | "high" | "medium" | "low";

/** One detection rule as the Production change step shows it (#5346). */
export interface DeployedRule {
  /** The id the integration returned for it. */
  id: string;
  technique: string | null;
  severity: RuleSeverity | null;
  /** The drafted rule it deploys, by technique; null when the push names no technique of a drafted rule. */
  rule: CtemCaseDetectionRule | null;
}

/** A rule id, its technique and, in brackets, its severity, as a push describes it ("717 T1486 encryption (high)"). */
const RULE_IN_PUSH = /\b(\d+)\s+(T\d{4}(?:\.\d{3})?)\b[^,;()]*(?:\((critical|high|medium|low)\))?/gi;

/** An ATT&CK technique id, wherever it sits in a text ("T1486 Data Encrypted for Impact", "T1486.sigma"). */
const TECHNIQUE_ID = /\bT\d{4}(?:\.\d{3})?\b/i;

/**
 * The technique id of a drafted rule, upper-cased: the case read carries the gap's technique as written, often with
 * its name ("T1486 Data Encrypted for Impact"), so the id is taken out of it, else out of the file name (UX R1 B1).
 */
function techniqueOf(rule: Pick<CtemCaseDetectionRule, "technique" | "filename">): string | null {
  const found = rule.technique?.match(TECHNIQUE_ID)?.[0] ?? rule.filename.match(TECHNIQUE_ID)?.[0];
  return found ? found.toUpperCase() : null;
}

/** A top-level `title:` / `level:` line of a rule's text (Sigma YAML, quotes stripped). */
function ruleField(text: string, field: "title" | "level"): string | null {
  const match = text.match(new RegExp(`^${field}:[ \\t]*(.+?)[ \\t]*$`, "m"));
  const value = match?.[1]?.replace(/^['"]|['"]$/g, "").trim();
  return value ? value : null;
}

/**
 * What a drafted rule detects, as its chip names it (Sam, 13 Dec 2026: never the bare technique): the title the
 * backend read out of the rule, else the rule text's own `title:`, else its file name.
 */
export function ruleTitle(rule: Pick<CtemCaseDetectionRule, "filename" | "text"> & { title?: string | null }): string {
  return rule.title?.trim() || ruleField(rule.text ?? "", "title") || rule.filename;
}

/** A drafted rule's chip label: its title, and the suffix that tells it apart from a chip of the same title. */
export interface RuleChipLabel {
  title: string;
  /** "(T1486)" when another chip shares the title; "(T1003, 2)" when title and technique both collide; else null. */
  suffix: string | null;
}

/** The whole label a chip and its accessible name read: the title, then its suffix. */
export function ruleChipText(label: RuleChipLabel): string {
  return label.suffix ? `${label.title} ${label.suffix}` : label.title;
}

/**
 * The chip label of each rule of one list, keyed by file name (the one unique name of a rule on a case; #5368): its
 * title, with a suffix when another chip of the list shares the title: the technique ("(T1486)"), and an ordinal when
 * title and technique both collide ("(T1003, 2)"; "(2)" with no technique). Never the file name: the backend names a
 * drafted file "<title> (<technique>).sigma", so it repeats the title and is cut with it (UX r1 B1 on #5370). The
 * suffix is drawn apart from the title, which alone truncates, so two chips never read the same on screen.
 */
export function ruleChipLabels(
  rules: readonly (Pick<CtemCaseDetectionRule, "filename" | "text" | "technique"> & { title?: string | null })[],
): Map<string, RuleChipLabel> {
  const titles = rules.map((rule) => ruleTitle(rule));
  const count = (key: string, keys: readonly string[]) => keys.filter((other) => other === key).length;
  const techniques = rules.map((rule, index) => (count(titles[index], titles) > 1 ? techniqueOf(rule) : null));
  // Title and technique (or no technique) as one key: a key shared by several chips numbers them in list order.
  const keys = rules.map((_, index) => `${titles[index]}\u0000${techniques[index] ?? ""}`);
  return new Map(
    rules.map((rule, index) => {
      const title = titles[index];
      if (count(title, titles) < 2) return [rule.filename, { title, suffix: null }];
      const technique = techniques[index];
      const ordinal = count(keys[index], keys) > 1 ? count(keys[index], keys.slice(0, index + 1)) : null;
      const parts = [technique, ordinal === null ? null : String(ordinal)].filter((part): part is string => Boolean(part));
      return [rule.filename, { title, suffix: parts.length > 0 ? `(${parts.join(", ")})` : null }];
    }),
  );
}

/** The severity a rule's own text declares (a Sigma `level`; `informational` is no severity). */
function ruleLevel(rule: Pick<CtemCaseDetectionRule, "text"> | null | undefined): RuleSeverity | null {
  const level = ruleField(rule?.text ?? "", "level")?.toLowerCase();
  return level === "critical" || level === "high" || level === "medium" || level === "low" ? level : null;
}

/** Ids in their numeric order when they are all numbers (a push may list them in any order), else as given. */
function inIdOrder(ids: readonly string[]): string[] {
  return ids.every((id) => /^\d+$/.test(id)) ? [...ids].sort((a, b) => Number(a) - Number(b)) : [...ids];
}

/**
 * The detection rules a push deployed, one per returned id in its order: its technique and severity read from what
 * was pushed, and the drafted rule of that technique. Never a tool name or a raw sentence (#5346).
 */
export function deployedRules(change: AppliedChange, drafted: readonly CtemCaseDetectionRule[] | null | undefined): DeployedRule[] {
  const read = new Map<string, { technique: string; severity: RuleSeverity | null }>();
  for (const match of change.pushed.matchAll(RULE_IN_PUSH)) {
    const [, id, technique, severity] = match;
    if (!change.ids.includes(id) || read.has(id)) continue;
    read.set(id, { technique: technique.toUpperCase(), severity: (severity?.toLowerCase() as RuleSeverity | undefined) ?? null });
  }
  return inIdOrder(change.ids).map((id) => {
    const found = read.get(id);
    const technique = found?.technique ?? null;
    const rule = technique ? (drafted ?? []).find((r) => techniqueOf(r) === technique) ?? null : null;
    // The push's own words first, else the level the rule itself declares.
    return { id, technique, severity: found?.severity ?? ruleLevel(rule), rule };
  });
}

/** Whether a push left its rules raising alerts only, with no response action. */
export function pushIsAlertOnly(change: AppliedChange): boolean {
  return /alert[s]?[ -]only/i.test(change.pushed);
}

/** The drafted rules no push deployed yet: the ones the Fix chosen step still shows as drafted. */
export function draftedOnly(drafted: readonly CtemCaseDetectionRule[] | null | undefined, deployed: readonly DeployedRule[]): CtemCaseDetectionRule[] {
  const pushed = new Set(deployed.map((d) => d.rule?.filename).filter(Boolean));
  return (drafted ?? []).filter((rule) => !pushed.has(rule.filename));
}

/** The system a change went to, without the agent or capability its integration name carries in brackets. */
export function changeSystem(change: Pick<AppliedChange, "integration">): string {
  return change.integration.replace(/\s*\([^)]*\)\s*$/, "").trim() || change.integration;
}

/** Returned ids in words: a run of consecutive numbers as a range ("717-720"), else listed. */
export function idsInWords(ids: readonly string[]): string {
  const numbers = ids.map(Number);
  const sorted = [...numbers].sort((a, b) => a - b);
  const consecutive = ids.length > 2 && numbers.every(Number.isInteger) && sorted.every((n, i) => i === 0 || n === sorted[i - 1] + 1);
  return consecutive ? `${sorted[0]}-${sorted[sorted.length - 1]}` : ids.join(", ");
}

/** A revert sentence that names a tool or an API call (snake_case words) is never drawn (#5346). */
export function humanRevert(rollback: string): string | null {
  const text = rollback.trim();
  return text && !/\b[a-z]+(?:_[a-z]+){1,}\b/.test(text) ? text : null;
}

/** The mode of the case's Mobilize step from what it holds; null when nothing was mobilized yet. */
export function mobilizationMode(changes: readonly AppliedChange[], tickets: readonly CtemCaseTicket[] | undefined): MobilizationMode | null {
  const hasTicket = (tickets ?? []).length > 0;
  const hasChange = changes.length > 0;
  if (hasTicket && hasChange) return "both";
  if (hasChange) return "applied_change";
  if (hasTicket) return "ticket";
  return null;
}
