// SPDX-License-Identifier: Apache-2.0

/**
 * The state of an exposure finding at its source (#5287), the pure half shared by its chip and its column: open while
 * the source still reports the finding, fixed once a complete read no longer lists it or the source names it resolved
 * (`exposure_findings.record`, `mark_fixed_at_source`), open again when the source reports it again. Ignored or deleted
 * (#6858): the source dropped it, which proves no fix.
 */
export type FindingState = "open" | "fixed" | "ignored" | "deleted";

/** The fields of a finding row its state is read from (`exposure_findings.to_dict`). */
export interface FindingStateFields {
  state: string;
  fixed_at?: string | null;
  /** When it left the open state, whatever it ended in (#6858). */
  ended_at?: string | null;
}

/** The finding states as the chip and the filter name them, open first. @i18n-keys */
export const FINDING_STATE_LABEL = {
  open: "Open (finding)",
  ignored: "Ignored (finding)",
  deleted: "Deleted (finding)",
  fixed: "Fixed (finding)",
} as const satisfies Record<FindingState, string>;

const ORDER = Object.keys(FINDING_STATE_LABEL);

export const isFindingState = (value: string): value is FindingState => ORDER.includes(value);

/** Open first when ascending (the lifecycle order); an unknown state last. */
export function findingStateRank(state: string): number {
  return isFindingState(state) ? ORDER.indexOf(state) : ORDER.length;
}
