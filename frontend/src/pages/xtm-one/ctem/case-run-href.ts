// SPDX-License-Identifier: Apache-2.0

/**
 * The run page path a case note's References line links ("Run", #4375). The case page draws no
 * link or button to a run any more (#5128): a run is a technical detail the case reader does
 * not need; only a reference the analyst wrote into a note keeps its link. A run id that is not a
 * full UUID (the 8-character form a note may name) has no path: the run page could not open it.
 */
import { UUID } from "./note-references";

/** The run page path of *runId*, or null when the id is not a full run UUID. */
export function caseRunHref(runId: string | null | undefined): string | null {
  return runId && UUID.test(runId) ? `/operations/executions/${runId}` : null;
}
