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
      dayRows: [],
      now: NOW,
      inScope: STAGE_STATES.in_scope ?? [],
      dueFlags: caseDueFlags,
    });
    expect(f.overdue).toEqual({ total: 2, byState: { waiting_decision: 1, remediating: 1 } });
  });

  it("compares the signals kept in scope over 72 h with the 72 h before", () => {
    const day = (ago: number) => iso(Date.parse("2026-12-09T00:00:00Z") - ago * 24 * H);
    const f = tileFigures({
      cases: [],
      dayRows: [
        { recorded_day: day(0), state: "confirmed", count: 4 },
        { recorded_day: day(1), state: "new", count: 10 },
        { recorded_day: day(2), state: "watchlist", count: 3 },
        { recorded_day: day(4), state: "case_opened", count: 5 },
        { recorded_day: day(8), state: "confirmed", count: 50 },
      ],
      now: NOW,
      inScope: STAGE_STATES.in_scope ?? [],
      dueFlags: caseDueFlags,
    });
    expect(f.newSignals.current).toBe(7);
    expect(f.newSignals.received).toBe(17);
    expect(f.newSignals.previous).toBe(5);
    expect(f.newSignals.daily).toEqual([0, 0, 5, 0, 3, 0, 4]);
  });

  it("counts the cases resolved in the last day against the day before", () => {
    const f = tileFigures({
      cases: [
        { state: "resolved", state_since: iso(NOW - 2 * H), due_at: null, accepted_until: null },
        { state: "resolved", state_since: iso(NOW - 30 * H), due_at: null, accepted_until: null },
        { state: "resolved", state_since: iso(NOW - 40 * 24 * H), due_at: null, accepted_until: null },
      ],
      dayRows: [],
      now: NOW,
      inScope: [],
      dueFlags: caseDueFlags,
    });
    expect(f.resolved).toEqual({ lastDay: 1, dayBefore: 1, window: 2 });
  });
});
