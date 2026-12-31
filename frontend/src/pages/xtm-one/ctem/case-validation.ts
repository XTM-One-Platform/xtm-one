// SPDX-License-Identifier: Apache-2.0

/**
 * The validation of a case in words (CTEM-12-UI): the validation references
 * the case holds (`validation_record.record_validation`: provider, result,
 * `run_order`) and gate A (`ctem.validation.non_readonly`, CTEM-34), read from
 * the case's own `gate` events. The platform never classifies an inject
 * (#1810): an old reference that carries `safe_mode` is stored as written and
 * not rendered. Pure: the case page draws these, nothing here reads the network.
 */
import type { CtemCaseScenario, CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";

/** Gate A: the decision to launch an OpenAEV validation (`builtin_fleet_docs` CTEM catalog). */
export const VALIDATION_GATE = "ctem.validation.non_readonly";

/** The provider of a validation a person records on the case page (`validationBody`, #7345). */
export const BY_PERSON = "manual";

/** The work item a waiting gate A opens (the key the CTEM orchestrator personas give it). */
export function validationDecisionKey(caseId: string): string {
  return `ctem:validation:${caseId}`;
}

type Validation = NonNullable<CtemCaseSummary["validations"]>[number];

/** How many checks a step shows before the rest folds. */
export const CHECKS_SHOWN = 3;

/**
 * The checks of a case by step (#7475), each newest first (the store keeps them newest last): the ones that say whether
 * the weakness is there, the ones made after the fix, and the ones older than the last reopening. The server says which;
 * an older API leaves it to the kind of evidence.
 */
export function checksByStep(validations: readonly Validation[] | undefined): Record<"exposure" | "retest" | "earlier", Validation[]> {
  const out = { exposure: [] as Validation[], retest: [] as Validation[], earlier: [] as Validation[] };
  for (const v of [...(validations ?? [])].reverse()) {
    out[v.earlier ? "earlier" : (v.step ?? (isExposureProof(v) ? "exposure" : "retest"))].push(v);
  }
  return out;
}

/** The remediation kinds a version settles (backend `VERSION_REMEDIATIONS`). */
const VERSION_KINDS: ReadonlySet<string> = new Set(["patch", "upgrade"]);

/**
 * What an inconclusive check lacked (#2466, #7475): the running version on a case a version settles (or of unknown
 * kind), a control host that answered on an open port. Null when nothing of the kind would settle it, or when the
 * platform itself answered "inconclusive" (#6849).
 */
export function checkLacked(
  v: Pick<Validation, "result" | "evidence_type" | "run" | "control">,
  remediationKind: string | null | undefined,
): "version" | "control" | null {
  if (v.result !== "inconclusive" || v.evidence_type !== "validation" || v.run?.reported === "inconclusive") return null;
  if (!remediationKind || VERSION_KINDS.has(remediationKind)) return "version";
  return remediationKind === "close_exposure" && v.control?.answered !== true ? "control" : null;
}

/** The seconds a decision may be written after the close it made. */
const SAME_MOMENT_MS = 60_000;

/** Whether the decision answered at *decidedAt* is the one a newer check contradicts (#7475). */
export function isContradicted(decidedAt: string | null | undefined, contradiction: { closed_at: string } | null | undefined): boolean {
  if (!decidedAt || !contradiction) return false;
  return Date.parse(decidedAt) <= Date.parse(contradiction.closed_at) + SAME_MOMENT_MS;
}

/**
 * The initial exposure proof of a case (#2118, #4802): the read that found the weakness before any fix
 * (`evidence_type` exposure), drawn apart from the re-tests so a failed proof never reads as a failed re-test.
 */
export function isExposureProof(v: { evidence_type?: string | null }): boolean {
  return (v.evidence_type ?? "").trim().toLowerCase() === "exposure";
}

/**
 * Why the scenario is not playable, each kind counted apart (#5355): no payload, disabled for
 * safety, no scoped platform can run it. The disabled ones carry a payload: never counted as
 * "no payload". An older case read without the split counts `techniques_missing` as before.
 */
export function untestedReasons(
  scenario: Pick<CtemCaseScenario, "techniques_missing" | "techniques_no_payload" | "techniques_disabled" | "techniques_incompatible">,
  t_i18n: (id: string, values?: Record<string, string | number>) => string,
): string[] {
  const noPayload = scenario.techniques_no_payload ?? (scenario.techniques_disabled == null ? scenario.techniques_missing : null) ?? 0;
  const disabled = scenario.techniques_disabled ?? 0;
  const incompatible = scenario.techniques_incompatible ?? 0;
  const out: string[] = [];
  if (noPayload > 0) out.push(t_i18n("{count, plural, one {# without a payload} other {# without a payload}}", { count: noPayload }));
  if (disabled > 0) out.push(t_i18n("{count, plural, one {# disabled for safety} other {# disabled for safety}}", { count: disabled }));
  if (incompatible > 0) out.push(t_i18n("{count, plural, one {# no scoped platform can run} other {# no scoped platform can run}}", { count: incompatible }));
  return out;
}

/** The part of a decision work item the chosen label is read from. */
export interface AnsweredDecision {
  payload?: Record<string, unknown> | null;
  ask?: { options?: readonly { key: string; label: string }[] | null } | null;
}

function sameKey(a: unknown, key: string): boolean {
  return typeof a === "string" && a.toLowerCase() === key.toLowerCase();
}

/**
 * The label of the option a person chose on gate A (UX rounds 1 and 2 B1:
 * never the key alone). An answered item has no ask any more: the answer
 * endpoint clears it and stores the choice in `payload.answer`
 * ({option, label}), so that is read first; the ask's options are a second
 * source for an item still carrying them. Null when the item or the option is
 * not visible to the viewer: the card then names the key.
 */
export function chosenOptionLabel(
  item: AnsweredDecision | null | undefined,
  key: string | null | undefined,
): string | null {
  if (!key || !item) return null;
  const answer = item.payload?.answer as { option?: unknown; label?: unknown } | undefined;
  if (answer && sameKey(answer.option, key) && typeof answer.label === "string" && answer.label.trim()) {
    return answer.label.trim();
  }
  const label = item.ask?.options?.find((o) => sameKey(o.key, key))?.label?.trim();
  return label || null;
}

/**
 * Why gate A passed automatically: the fleet's level or pin runs it without a
 * person (#1810: never a class of the inject). Null when it did not pass
 * automatically.
 */
export function autoPassReason(outcome: string | null | undefined): "fleet_runs" | null {
  return outcome === "passed_automatically" ? "fleet_runs" : null;
}
