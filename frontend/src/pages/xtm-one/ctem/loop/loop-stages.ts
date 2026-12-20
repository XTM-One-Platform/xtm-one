// SPDX-License-Identifier: Apache-2.0

/**
 * The ten stages of the CTEM loop (dev-docs/ctem-loop-visibility.md section 2)
 * and where one signal stands in them: a pure function of the signal as the API
 * answers it, so the loop trace, a stage counter and a test all read the same
 * answer. A stage the signal's state cannot tell yet is "not reached", never
 * guessed.
 */
import type { CtemSignal, CtemSignalState } from "@/hooks/api/useCtemSignalsApi";

export const LOOP_STAGES = [
  { key: "signal", label: "Signal received" },
  { key: "reconcile", label: "Reconcile" },
  { key: "scope", label: "Scope gate" },
  { key: "case", label: "Case opened" },
  { key: "prioritize", label: "Prioritize" },
  { key: "validate", label: "Validate" },
  { key: "decide", label: "Decide" },
  { key: "mobilize", label: "Mobilize" },
  { key: "retest", label: "Re-test" },
  { key: "close", label: "Close and feed back" },
] as const;

type LoopStageKey = (typeof LOOP_STAGES)[number]["key"];
/**
 * passed: done; current: the object waits here; stopped: the loop ends here, with its reason;
 * parked: an unmatched signal rests here until the inventory holds its subject, no fault (#1505);
 * skipped: the case went past this stage without entering it (#4447 UX round 1 B1), never "passed".
 */
type LoopStageStatus = "passed" | "current" | "stopped" | "parked" | "skipped" | "not_reached";

export interface LoopStageView {
  key: LoopStageKey;
  label: string;
  status: LoopStageStatus;
  /** When the stage was reached, when the signal tells it. */
  at: string | null;
  /**
   * #6305: the case reached this stage before this signal joined it, so `at` is the case's time,
   * never the signal's: the trace labels it as the case's step.
   */
  beforeJoin?: boolean;
  /** #6305: on the "Case opened" stage of a signal that joined an older case, when the case itself was opened. */
  caseOpenedAt?: string | null;
}

/**
 * #6328 UX round 1 B1: the `to_validate` codes the case step writes AFTER the scope gate sent the signal to a
 * case (`ctem_case_loop.park_not_running`, `park_pir_desk_hits`): the signal passed Reconcile and the gate and
 * is parked at "Case opened", never at Reconcile. Its chip reads "Waiting for a case", never "Unmatched".
 */
const PARKED_AFTER_GATE_CODES: ReadonlySet<string> = new Set(["upgrade_asset_not_running_product", "pir_desk_hits_no_case"]);

/** Whether a signal is parked at the case step after the gate passed (#6328 UX round 1 B1). */
export function parkedAfterGate(state: string, decision: { reason_code?: string | null } | null | undefined): boolean {
  return state === "to_validate" && PARKED_AFTER_GATE_CODES.has(decision?.reason_code ?? "");
}

/** The stage index each state has passed, and the one it waits at or stopped at. */
const STATE_PLACE: Record<CtemSignalState, { passed: number; at: number; stopped: boolean; parked?: boolean }> = {
  new: { passed: 0, at: 1, stopped: false },
  confirmed: { passed: 1, at: 2, stopped: false },
  to_validate: { passed: 0, at: 1, stopped: true, parked: true },
  discarded: { passed: 0, at: 1, stopped: true },
  watchlist: { passed: 1, at: 2, stopped: true },
  case_opened: { passed: 3, at: 4, stopped: false },
};

/**
 * The ten stages as one signal reached them. A `case_opened` signal read with its
 * `case_progress` (#4447) places the stages after "Case opened" from its case: the stages
 * the case went through are passed with the time it reached them, a stage it went past
 * without entering is skipped, the one it waits at is current, a closed case passes (or
 * stops at) "Close and feed back". Without it the
 * signal waits at Prioritize, never a guess.
 */
export function signalLoop(signal: Pick<CtemSignal, "state" | "first_seen_at" | "decision" | "case_progress">): LoopStageView[] {
  const progress = signal.state === "case_opened" ? signal.case_progress : null;
  if (progress) return caseLoop(signal, progress);
  // A confirmed signal the gate sent to a case passed the scope gate and waits
  // for the case step (CTEM-03); a confirmed one with no decision waits at the gate.
  const place = parkedAfterGate(signal.state, signal.decision)
    ? { passed: 2, at: 3, stopped: true, parked: true }
    : signal.state === "confirmed" && signal.decision?.outcome === "case"
      ? { passed: 2, at: 3, stopped: false }
      : (STATE_PLACE[signal.state] ?? STATE_PLACE.new);
  const stopStatus: LoopStageStatus = "parked" in place && place.parked ? "parked" : "stopped";
  const decidedAt = signal.decision?.decided_at ?? null;
  return LOOP_STAGES.map((stage, index) => {
    let status: LoopStageStatus = "not_reached";
    if (index <= place.passed) status = "passed";
    else if (index === place.at) status = place.stopped ? stopStatus : "current";
    let at: string | null = null;
    if (index === 0) at = signal.first_seen_at;
    else if (status !== "not_reached" && status !== "current" && index <= place.at) at = decidedAt;
    return { key: stage.key, label: stage.label, status, at };
  });
}

/** Epoch milliseconds of an ISO time, null for none or an unreadable one. */
function epoch(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const value = Date.parse(iso);
  return Number.isNaN(value) ? null : value;
}

/**
 * The stages of a `case_opened` signal placed by its case's progress (#4447). A signal that joined
 * a case already open (#6305) reads "Joined the case" at its own join time, the case's opening beside
 * it, and every later stage the case finished before the join is marked `beforeJoin`: its date is the
 * case's, never the signal's. Without a join time the signal's decision (then its first sighting)
 * bounds it, so no stage earlier than the signal is ever drawn as the signal's own.
 */
function caseLoop(
  signal: Pick<CtemSignal, "first_seen_at" | "decision">,
  progress: NonNullable<CtemSignal["case_progress"]>,
): LoopStageView[] {
  const at = LOOP_STAGES.findIndex((stage) => stage.key === progress.stage);
  const here = at < 0 ? LOOP_STAGES.findIndex((stage) => stage.key === "prioritize") : at;
  const decidedAt = signal.decision?.decided_at ?? null;
  const reached = progress.reached as Partial<Record<LoopStageKey, string | null>>;
  const prioritize = LOOP_STAGES.findIndex((stage) => stage.key === "prioritize");
  const joinedAt = progress.joined_at ?? decidedAt ?? signal.first_seen_at;
  const join = epoch(joinedAt);
  const opened = epoch(progress.case_opened_at);
  // The signal opened its case when the case is no older than the join: the trace is unchanged.
  const joinedOlder = join !== null && opened !== null && opened < join;
  return LOOP_STAGES.map((stage, index) => {
    let status: LoopStageStatus = "not_reached";
    // Prioritize opens every case; a later stage the case never entered (no time in its
    // history) was skipped, e.g. a case closed as not relevant from Decide.
    if (index < here) status = index > prioritize && !(stage.key in reached) ? "skipped" : "passed";
    else if (index === here) status = progress.status;
    let time: string | null = null;
    if (index === 0) time = signal.first_seen_at;
    else if (index <= 3) time = decidedAt;
    else if (status !== "not_reached" && status !== "skipped") time = reached[stage.key] ?? null;
    if (stage.key === "case" && joinedOlder) {
      return { key: stage.key, label: "Joined the case", status, at: joinedAt, caseOpenedAt: progress.case_opened_at ?? null };
    }
    const reachedAt = epoch(time);
    // #6317 UX round 1 B1: only a stage the case finished before the join is the case's step; the stage it waits at now stays the signal's.
    const beforeJoin = index > 3 && status === "passed" && join !== null && reachedAt !== null && reachedAt < join;
    return beforeJoin ? { key: stage.key, label: stage.label, status, at: time, beforeJoin } : { key: stage.key, label: stage.label, status, at: time };
  });
}

/** The stage a signal waits at or stopped at, for its one-line summary. */
export function currentStage(stages: LoopStageView[]): LoopStageView | undefined {
  return stages.find((s) => s.status === "current" || s.status === "stopped" || s.status === "parked");
}

