// SPDX-License-Identifier: Apache-2.0
// What the empty Cases page says about the signals no case took (#7336).

import { describe, expect, it } from "vitest";

import { signalsGuidance, signalsWaiting } from "./held-signals";

const POLICY = "/ctem/cases/configuration";

describe("signalsWaiting", () => {
  it.each(["new", "confirmed"])("is true while a %s signal waits", (state) => {
    expect(signalsWaiting([{ state, reason_code: null, count: 1 }])).toBe(true);
  });

  it("is false once every signal is decided", () => {
    expect(signalsWaiting([{ state: "discarded", reason_code: "no_open_port", count: 4 }])).toBe(false);
  });
});

describe("signalsGuidance", () => {
  it("invites to connect a source when no signal was received", () => {
    expect(signalsGuidance([])).toEqual({ kind: "no_signal", count: 0, href: "/ctem/signals/configuration/paths" });
  });

  it("names the reason that holds the most watchlist signals, with its own count", () => {
    expect(
      signalsGuidance([
        { state: "watchlist", reason_code: "below_severity_floor", count: 111_362 },
        { state: "watchlist", reason_code: "criticality_unknown", count: 168_666 },
        { state: "to_validate", reason_code: "subject_unresolved", count: 900_000 },
      ]),
    ).toEqual({ kind: "criticality_unknown", count: 168_666, href: "/ctem/inventory?a_f_criticality=unknown" });
  });

  it.each(["below_severity_floor", "below_scope_threshold"])("sends %s to the exposure policy", (code) => {
    expect(signalsGuidance([{ state: "watchlist", reason_code: code, count: 3 }])).toEqual({ kind: code, count: 3, href: POLICY });
  });

  it("adds up the other rules of the policy", () => {
    expect(
      signalsGuidance([
        { state: "watchlist", reason_code: "score_below_policy", count: 4 },
        { state: "watchlist", reason_code: "primary_asset_below_policy", count: 3 },
        { state: "watchlist", reason_code: "below_severity_floor", count: 5 },
      ]),
    ).toEqual({ kind: "policy", count: 7, href: POLICY });
  });

  it("counts the whole watchlist when no setting explains the largest share", () => {
    expect(
      signalsGuidance([
        { state: "watchlist", reason_code: "accepted_risk", count: 6 },
        { state: "watchlist", reason_code: null, count: 1 },
        { state: "watchlist", reason_code: "criticality_unknown", count: 2 },
      ]),
    ).toEqual({ kind: "watchlist", count: 9, href: "/ctem/signals?state=watchlist" });
  });

  it("names the unmatched signals when the watchlist is empty", () => {
    expect(signalsGuidance([{ state: "to_validate", reason_code: "subject_unresolved", count: 2 }])).toEqual({
      kind: "unmatched",
      count: 2,
      href: "/ctem/signals?state=to_validate",
    });
  });

  it("says nothing when signals were received and none is held", () => {
    expect(signalsGuidance([{ state: "case_closed", reason_code: "in_scope", count: 2 }, { state: "discarded", reason_code: "no_open_port", count: 1 }])).toBeNull();
  });
});
