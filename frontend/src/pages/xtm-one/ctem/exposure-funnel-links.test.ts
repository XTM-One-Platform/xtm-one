// SPDX-License-Identifier: Apache-2.0

/**
 * The truth rule of the home exposure funnel and its 72 h tile (#4492, retest FAIL of #4501): every
 * figure opens the list it counts. Each stage href filters exactly the stage's STAGE_STATES, the list
 * that filter keeps adds up to the figure, "In work" opens the open cases not waiting, the 72 h tile
 * opens the in-scope signals created in its own window, and the last drop label stays inside the flow.
 */
import { describe, expect, it } from "vitest";

import { CTEM_OPEN_CASE_STATES, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { signalFilterMembers, type CtemSignalCountRow } from "@/hooks/api/useCtemSignalsApi";

import { applyCaseQuickFilters, readCaseScope } from "./cases-quick-filters";
import {
  BRANCH_HREF,
  buildExposureFunnel,
  caseBranch,
  dropLabelLeft,
  exposureFlowLayout,
  exposureHairlinePath,
  exposureStrandPath,
  EXPOSURE_FLOW_HEIGHT,
  strandReach,
  STAGE_HREF,
  STAGE_STATES,
  type ExposureFunnelStageKey,
} from "./exposure-funnel";
import { readSignalsView } from "./loop/signals-route";
import { newSignalsHref, newSignalsSince, tileFigures } from "./number-tiles";

const ROWS: CtemSignalCountRow[] = [
  { state: "new", source: "opencti", count: 40 },
  { state: "discarded", source: "opencti", count: 25 },
  { state: "to_validate", source: "openaev", count: 9 },
  { state: "watchlist", source: "opencti", count: 2 },
  { state: "confirmed", source: "openaev", count: 5 },
  { state: "case_opened", source: "opencti", count: 7 },
  { state: "case_closed", source: "openaev", count: 4 },
];

const viewOf = (href: string) => readSignalsView(new URLSearchParams(href.split("?")[1] ?? ""));

/** The rows a Signals list view keeps from the counts, the way the server's stage view filters them. */
function listTotal(href: string): number {
  const { state } = viewOf(href);
  if (state === null) return ROWS.reduce((sum, r) => sum + r.count, 0);
  const members: readonly string[] = signalFilterMembers(state);
  return ROWS.filter((r) => r.state != null && members.includes(r.state)).reduce((sum, r) => sum + r.count, 0);
}

describe("exposure funnel links (#4492 truth rule)", () => {
  const stages = buildExposureFunnel(ROWS, "source").stages;

  it("filters each stage's list on exactly the stage's states", () => {
    for (const key of Object.keys(STAGE_HREF) as ExposureFunnelStageKey[]) {
      const { state } = viewOf(STAGE_HREF[key]);
      const expected = STAGE_STATES[key];
      if (expected === null) expect(state).toBeNull();
      else expect(state && [...signalFilterMembers(state)].sort()).toEqual([...expected].sort());
    }
  });

  it("opens a list whose total equals the figure, at every stage", () => {
    for (const stage of stages) expect(listTotal(STAGE_HREF[stage.key])).toBe(stage.total);
    // In scope: to validate 9, watchlist 2, confirmed 5, open case 7, closed case 4 (the retest opened 9 of them).
    expect(stages.find((s) => s.key === "in_scope")?.total).toBe(27);
  });

  it("opens In work on the open cases not waiting for a decision", () => {
    const counts = { new: 1, analyzing: 2, waiting_decision: 4, remediating: 3, validating: 1, resolved: 9, accepted_risk: 2 };
    const cases = Object.entries(counts).flatMap(([state, n]) =>
      Array.from({ length: n }, (_, i) => ({ id: `${state}-${i}`, state }) as unknown as CtemCaseSummary),
    );
    const branch = caseBranch(counts);
    const scopeOf = (href: string) => readCaseScope(new URLSearchParams(href.split("?")[1] ?? "").get("state"));
    expect(applyCaseQuickFilters(cases, scopeOf(BRANCH_HREF.inWork), [], 0, null)).toHaveLength(branch.inWork);
    expect(applyCaseQuickFilters(cases, scopeOf(BRANCH_HREF.waiting), [], 0, null)).toHaveLength(branch.waiting);
    expect(applyCaseQuickFilters(cases, scopeOf(BRANCH_HREF.open), [], 0, null)).toHaveLength(branch.open);
    expect(CTEM_OPEN_CASE_STATES.length).toBeGreaterThan(1);
  });
});

describe("72 h tile link (#4492 truth rule)", () => {
  it("opens the in-scope signals created in the hours the tile sums", () => {
    const now = Date.parse("2026-12-09T17:40:00Z");
    const view = viewOf(newSignalsHref(now));
    expect(view.state).toBe("in_scope");
    expect(view.recordedSince).toBe(newSignalsSince(now));
    const since = Date.parse(newSignalsSince(now));
    // Buckets at the window's first hour and the hour before it: only the first is counted and listed.
    const hourRows: CtemSignalCountRow[] = [
      { recorded_hour: new Date(since).toISOString(), state: "to_validate", count: 3 },
      { recorded_hour: new Date(since - 3600_000).toISOString(), state: "to_validate", count: 5 },
      { recorded_hour: "2026-12-09T17:00:00.000Z", state: "watchlist", count: 2 },
      { recorded_hour: "2026-12-09T17:00:00.000Z", state: "new", count: 7 },
    ];
    const figures = tileFigures({ cases: [], hourRows, now, inScope: STAGE_STATES.in_scope ?? [], dueFlags: () => [] });
    const members: readonly string[] = signalFilterMembers("in_scope");
    const listed = hourRows
      .filter((r) => Date.parse(r.recorded_hour ?? "") >= since && r.state != null && members.includes(r.state))
      .reduce((sum, r) => sum + r.count, 0);
    expect(figures.newSignals.current).toBe(5);
    expect(listed).toBe(figures.newSignals.current);
  });
});

describe("drop label placement (#4492 D2)", () => {
  it("keeps the last drop label inside the flow box at the 1080 width", () => {
    // The retest: flow 809 px wide, the last label about 180 px long from its strand end, which ran to 840 px.
    const layout = exposureFlowLayout(buildExposureFunnel(ROWS, "source"), 809);
    const last = layout.steps[layout.steps.length - 1];
    for (const width of [180, 236]) {
      expect(last.labelX + width).toBeGreaterThan(809);
      const left = dropLabelLeft(last, width, layout.width);
      expect(left + width).toBeLessThanOrEqual(809);
      expect(left).toBeGreaterThanOrEqual(0);
    }
  });

  it("leaves a label that fits where its strand ends", () => {
    const layout = exposureFlowLayout(buildExposureFunnel(ROWS, "source"), 1400);
    const step = layout.steps[1];
    expect(dropLabelLeft(step, 120, layout.width)).toBe(step.labelX);
    expect(dropLabelLeft(step, 0, layout.width)).toBe(step.labelX);
  });

  it("ends the connector before a label moved left (UX round 1, B1: hairline across the label at 1080)", () => {
    const layout = exposureFlowLayout(buildExposureFunnel(ROWS, "source"), 809);
    const last = layout.steps[layout.steps.length - 1];
    /** The right-most x a path draws, from its coordinates. */
    const rightMost = (d: string) => Math.max(...[...d.matchAll(/(-?[\d.]+),(-?[\d.]+)/g)].map((m) => Number(m[1])));
    // en (about 123 px) and fr (about 152 px) labels, as rendered in the round-1 lab at 1080.
    for (const width of [123, 152, 236]) {
      const left = dropLabelLeft(last, width, layout.width);
      if (left >= last.labelX) continue;
      expect(rightMost(exposureHairlinePath(layout, last, left))).toBeLessThanOrEqual(Math.max(left - 4, last.x + 4) + 0.05);
      // Over its split the strand bends above the label row instead: the round-2 case below asserts it on the row.
      if (left >= last.x + 8) expect(rightMost(exposureStrandPath(layout, last, left))).toBeLessThanOrEqual(left - 4 + 0.05);
    }
  });

  it("draws no strand point on the label row at or right of a label moved over its split (UX round 2, B2)", () => {
    const layout = exposureFlowLayout(buildExposureFunnel(ROWS, "source"), 809);
    const last = layout.steps[layout.steps.length - 1];
    // A last stage that drops something (the round-2 lab simulated 2 confirmed signals).
    const dropped = { ...last, strand: Math.max(last.strand, 8) };
    const row = dropped.labelY ?? EXPOSURE_FLOW_HEIGHT;
    /** Every coordinate pair a path names, control points included. */
    const points = (d: string) => [...d.matchAll(/(-?[\d.]+),(-?[\d.]+)/g)].map((m) => [Number(m[1]), Number(m[2])] as const);
    // en (about 123 px), fr (152 px) and ja (161 px) labels, as rendered in the round-2 lab at 1080.
    for (const width of [123, 152, 161, 236]) {
      const left = dropLabelLeft(dropped, width, layout.width);
      for (const d of [exposureStrandPath(layout, dropped, left), exposureHairlinePath(layout, dropped, left)]) {
        for (const [x, y] of points(d)) {
          if (y >= row - 10 && y <= row + 10) expect(x).toBeLessThan(left);
        }
      }
    }
  });

  it("keeps the connector's reach when the label stays at its strand end", () => {
    const layout = exposureFlowLayout(buildExposureFunnel(ROWS, "source"), 1400);
    const step = layout.steps[1];
    const left = dropLabelLeft(step, 120, layout.width);
    expect(strandReach(layout, step, left)).toBe(strandReach(layout, step));
    expect(exposureHairlinePath(layout, step, left)).toBe(exposureHairlinePath(layout, step));
  });

  it("never moves a label past the flow's left edge (the card ellipsizes a label wider than the flow)", () => {
    const layout = exposureFlowLayout(buildExposureFunnel(ROWS, "source"), 809);
    const last = layout.steps[layout.steps.length - 1];
    expect(dropLabelLeft(last, 1000, layout.width)).toBe(0);
  });
});
