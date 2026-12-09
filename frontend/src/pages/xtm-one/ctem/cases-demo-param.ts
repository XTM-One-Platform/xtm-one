// SPDX-License-Identifier: Apache-2.0

/**
 * The hidden route to the demo copies of cases (#3475, #3549, dev-docs/ctem-cases.md
 * "Demo cases"). A demo case is a copy made by `clone_ctem_case` for a recorded
 * walkthrough: outside the loop, in no count, hidden from the Cases list and board.
 *
 * Administrators reach the copies by the URL alone (`?c_demo=1`); no control, pill,
 * chip, badge, count or tooltip on screen says they exist or that the filter is on
 * (Sam, 3 Dec 2026: the product ships no demo switch). Anyone else's `c_demo=1` is
 * ignored, and the backend honours `include_demo` for an administrator only.
 */

/** The URL parameter of the hidden route: `1` lists the demo copies. */
export const CASES_DEMO_PARAM = "c_demo";

/** Whether the URL asks for the demo copies (pure). */
export function readShowDemo(value: string | null | undefined): boolean {
  return value === "1";
}
