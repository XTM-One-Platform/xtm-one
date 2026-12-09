// SPDX-License-Identifier: Apache-2.0

/** The home exposure funnel (#4492): stages nest, drops are differences, breakdowns add up. */
import { describe, expect, it } from "vitest";

import type { CtemSignalCountRow } from "@/hooks/api/useCtemSignalsApi";
import {
  buildExposureFunnel,
  caseBranch,
  EXPOSURE_FLOW_BAND,
  EXPOSURE_FLOW_MIN_STRAND,
  exposureFlowLayout,
  exposureLinePath,
  exposureStrandPath,
  MAX_BREAKDOWN_LINES,
  OTHER_KEY,
} from "./exposure-funnel";

const ROWS: CtemSignalCountRow[] = [
  { state: "new", source: "opencti", count: 40 },
  { state: "discarded", source: "opencti", count: 25 },
  { state: "to_validate", source: "openaev", count: 6 },
  { state: "watchlist", source: "opencti", count: 9 },
  { state: "confirmed", source: "openaev", count: 5 },
  { state: "case_opened", source: "opencti", count: 7 },
  { state: "case_opened", source: "openaev", count: 3 },
  { state: "case_closed", source: "openaev", count: 4 },
];

describe("buildExposureFunnel", () => {
  it("nests every stage in the one before it and drops the difference", () => {
    const { stages } = buildExposureFunnel(ROWS, "source");
    expect(stages.map((s) => s.total)).toEqual([99, 34, 19, 10]);
    expect(stages.map((s) => s.drop)).toEqual([null, 65, 15, 9]);
    for (let i = 1; i < stages.length; i += 1) {
      expect(stages[i].total).toBeLessThanOrEqual(stages[i - 1].total);
      expect(stages[i - 1].total - stages[i].total).toBe(stages[i].drop);
    }
  });

  it("splits every stage on the same lines, which add up to the stage", () => {
    const { stages, lines } = buildExposureFunnel(ROWS, "source");
    expect(lines).toEqual(["opencti", "openaev"]);
    for (const stage of stages) expect(stage.byLine.reduce((a, b) => a + b, 0)).toBe(stage.total);
    expect(stages[3].byLine).toEqual([7, 3]);
  });

  it("sums the lines past the cap into Other, last", () => {
    const rows: CtemSignalCountRow[] = Array.from({ length: MAX_BREAKDOWN_LINES + 2 }, (_, i) => ({
      state: "confirmed",
      trigger_path: `path_${i}`,
      count: 100 - i,
    }));
    const { lines, stages } = buildExposureFunnel(rows, "trigger_path");
    expect(lines).toHaveLength(MAX_BREAKDOWN_LINES);
    expect(lines[lines.length - 1]).toBe(OTHER_KEY);
    expect(stages[0].byLine.reduce((a, b) => a + b, 0)).toBe(stages[0].total);
  });

  it("answers zeros on no signal", () => {
    const { stages, lines } = buildExposureFunnel([], "lens");
    expect(lines).toEqual([]);
    expect(stages.map((s) => s.total)).toEqual([0, 0, 0, 0]);
  });
});

describe("exposureFlowLayout (thin band, drop strands, Sam 9 Dec 2026)", () => {
  it("starts thin, narrows at each stage and peels a strand off for each drop", () => {
    const model = buildExposureFunnel(ROWS, "source");
    const layout = exposureFlowLayout(model, 800);
    expect(layout.steps).toHaveLength(4);
    expect(layout.steps[0].height).toBe(EXPOSURE_FLOW_BAND);
    expect(layout.steps[0].strand).toBe(0);
    for (let i = 1; i < layout.steps.length; i += 1) {
      const step = layout.steps[i];
      expect(step.height).toBeLessThanOrEqual(layout.steps[i - 1].height);
      expect(step.strand).toBeGreaterThanOrEqual(EXPOSURE_FLOW_MIN_STRAND);
      expect(step.kept + step.strand).toBeCloseTo(step.entered);
      expect(step.height).toBeGreaterThanOrEqual(step.kept);
      expect(exposureStrandPath(layout, step)).toMatch(/^M[\d.]+,[\d.]+ C/);
    }
  });

  it("draws no strand where nothing dropped, and one band path per line", () => {
    const rows: CtemSignalCountRow[] = [{ state: "case_opened", source: "opencti", count: 5 }];
    const model = buildExposureFunnel(rows, "source");
    const layout = exposureFlowLayout(model, 600);
    expect(layout.steps.slice(1).every((s) => s.strand === 0)).toBe(true);
    expect(exposureLinePath(layout, model, 0)).toMatch(/Z$/);
    expect(exposureLinePath(layout, model, 1)).toBeNull();
  });

  it("lays nothing out on no signal", () => {
    const layout = exposureFlowLayout(buildExposureFunnel([], "source"), 600);
    expect(layout.steps.every((s) => s.height === 0 && s.strand === 0)).toBe(true);
  });
});

describe("caseBranch", () => {
  it("splits the open cases into waiting and in work, which add up", () => {
    const branch = caseBranch({ new: 1, analyzing: 2, waiting_decision: 40, remediating: 2, validating: 1, mitigated_watching: 3, resolved: 658, accepted_risk: 0 });
    expect(branch).toEqual({ open: 46, waiting: 40, inWork: 6, resolved: 658, watching: 3, acceptedRisk: 0 });
    expect(branch.waiting + branch.inWork).toBe(branch.open);
  });
});
