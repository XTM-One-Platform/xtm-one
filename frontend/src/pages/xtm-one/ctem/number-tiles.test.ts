// SPDX-License-Identifier: Apache-2.0

/** The home number tiles (#4492): each figure counts what its list shows. */
import { describe, expect, it } from "vitest";

import { caseDueFlags } from "./cases-due";
import { STAGE_STATES } from "./exposure-funnel";
import { tileFigures } from "./number-tiles";

const NOW = Date.parse("2026-12-09T12:00:00Z");
const H = 3600 * 1000;
const iso = (ms: number) => new Date(ms).toISOString();

describe("tileFigures", () => {
  it("counts the overdue open cases by state, as the list's overdue flag does", () => {
    const f = tileFigures({
      cases: [
        { state: "waiting_decision", state_since: null, due_at: iso(NOW - H), accepted_until: null },
        { state: "remediating", state_since: null, due_at: iso(NOW - 5 * H), accepted_until: null },
        { state: "remediating", state_since: null, due_at: iso(NOW + H), accepted_until: null },
        { state: "resolved", state_since: null, due_at: iso(NOW - H), accepted_until: null },
      ],
      hourRows: [],
      now: NOW,
      inScope: STAGE_STATES.in_scope ?? [],
      dueFlags: caseDueFlags,
    });
    expect(f.overdue).toEqual({ total: 2, byState: { waiting_decision: 1, remediating: 1 } });
  });

  it("compares the signals kept in scope over 72 h with the 72 h before, rolling from the current hour", () => {
    // NOW is 12:00Z: hour(h) is the bucket h hours before the current hour.
    const hour = (ago: number) => iso(NOW - ago * H);
    const f = tileFigures({
      cases: [],
      hourRows: [
        { recorded_hour: hour(0), state: "confirmed", count: 4 },
        { recorded_hour: hour(30), state: "new", count: 10 },
        { recorded_hour: hour(71), state: "watchlist", count: 3 },
        // 72 h ago and more: the window before, never the current one (a day bucket counted it as today).
        { recorded_hour: hour(72), state: "case_opened", count: 5 },
        { recorded_hour: hour(200), state: "confirmed", count: 50 },
      ],
      now: NOW,
      inScope: STAGE_STATES.in_scope ?? [],
      dueFlags: caseDueFlags,
    });
    expect(f.newSignals.current).toBe(7);
    expect(f.newSignals.received).toBe(17);
    expect(f.newSignals.previous).toBe(5);
    expect(f.newSignals.daily).toEqual([0, 0, 0, 5, 3, 0, 4]);
  });

  it("counts the cases resolved in the last day against the day before", () => {
    const f = tileFigures({
      cases: [
        { state: "resolved", state_since: iso(NOW - 2 * H), due_at: null, accepted_until: null },
        { state: "resolved", state_since: iso(NOW - 30 * H), due_at: null, accepted_until: null },
        { state: "resolved", state_since: iso(NOW - 40 * 24 * H), due_at: null, accepted_until: null },
      ],
      hourRows: [],
      now: NOW,
      inScope: [],
      dueFlags: caseDueFlags,
    });
    expect(f.resolved).toEqual({ lastDay: 1, dayBefore: 1, window: 2 });
  });
});
