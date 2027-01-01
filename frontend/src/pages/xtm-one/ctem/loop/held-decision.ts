// SPDX-License-Identifier: Apache-2.0

/**
 * The decisions only a restore lifts (backend `scoping/dismissal_codes.HELD_CODES`, #7548): a signal a person
 * dismissed, and one the platform set aside. "Check again" and "Dismiss signals" leave both as they are.
 */
import type { CtemDecisionRecord } from "@/hooks/api/useCtemSignalsApi";

const HELD_CODES: ReadonlySet<string> = new Set(["dismissed_by_user", "set_aside_by_platform"]);

/** Whether only a restore sends the signal of this decision through the loop again. */
export function heldUntilRestored(decision: CtemDecisionRecord | null | undefined): boolean {
  return HELD_CODES.has(decision?.reason_code ?? "");
}
