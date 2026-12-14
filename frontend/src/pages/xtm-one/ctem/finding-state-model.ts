// SPDX-License-Identifier: Apache-2.0

/**
 * The state of an exposure finding at its source (#5287), the pure half shared by its chip and its column: open while
 * the source still reports the finding, fixed once a complete read no longer lists it or the source names it resolved
 * (`exposure_findings.record`, `mark_fixed_at_source`), open again when the source reports it again.
 */
export type FindingState = "open" | "fixed";

/** The fields of a finding row its state is read from (`exposure_findings.to_dict`). */
export interface FindingStateFields {
  state: string;
  fixed_at?: string | null;
}

/** The finding states as the chip and the filter name them, open first. @i18n-keys */
export const FINDING_STATE_LABEL = { open: "Open (finding)", fixed: "Fixed (finding)" } as const satisfies Record<FindingState, string>;

export const isFindingState = (value: string): value is FindingState => value === "open" || value === "fixed";

/** Open first when ascending (the lifecycle order); an unknown state last. */
export function findingStateRank(state: string): number {
  return state === "open" ? 0 : state === "fixed" ? 1 : 2;
}
