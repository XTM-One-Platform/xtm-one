// SPDX-License-Identifier: Apache-2.0

/** The two metric widgets of each phase (#4492): stage facts read by label, actions from the gaps. */
import { describe, expect, it } from "vitest";

import { CTEM_STAGE_KEYS } from "@/lib/constants";
import { PHASE_METRICS, phaseMetricAction, phaseMetricRows, phaseMetricTextKeys } from "./phase-metrics";

const ALL = { opencti: true, openaev: true, opencrq: true };

describe("PHASE_METRICS", () => {
  it("gives every phase exactly two widgets", () => {
    for (const key of CTEM_STAGE_KEYS) expect(PHASE_METRICS[key]).toHaveLength(2);
  });

  it("lists every text a widget translates in its keys table", () => {
    const keys = new Set(phaseMetricTextKeys());
    for (const key of CTEM_STAGE_KEYS) {
      for (const spec of PHASE_METRICS[key]) {
        for (const text of [spec.title, spec.question, ...spec.facts, ...(spec.gap ? [spec.gap.text] : [])]) expect(keys.has(text), text).toBe(true);
      }
    }
  });
});

describe("phaseMetricRows", () => {
  it("reads a fact the stage did not compute as null, never 0, and a percentage as a share", () => {
    const rows = phaseMetricRows(PHASE_METRICS.discovery[0], [
      { label: "Threat-informed coverage", value: 42, unit: "%", kind: "derived" },
      { label: "Untested techniques", value: 17, unit: "", kind: "fact" },
    ]);
    expect(rows[0]).toEqual({ label: "Threat-informed coverage", value: 42, unit: "%", share: true });
    expect(rows.find((r) => r.label === "Threat techniques")?.value).toBeNull();
  });
});

describe("phaseMetricAction", () => {
  it("asks to connect the product that feeds the widget first", () => {
    const spec = PHASE_METRICS.validation[0];
    expect(phaseMetricAction(spec, phaseMetricRows(spec, []), { ...ALL, openaev: false }, false)).toEqual({ kind: "connect", product: "openaev" });
  });

  it("names the gap with its count and link when the gap fact is above zero", () => {
    const spec = PHASE_METRICS.discovery[0];
    const rows = phaseMetricRows(spec, [{ label: "Untested techniques", value: 17, unit: "", kind: "fact" }]);
    expect(phaseMetricAction(spec, rows, ALL, false)).toMatchObject({ kind: "gap", count: 17, href: "/ctem/validation" });
    const none = phaseMetricRows(spec, [{ label: "Untested techniques", value: 0, unit: "", kind: "fact" }]);
    expect(phaseMetricAction(spec, none, ALL, false)).toBeNull();
  });

  it("treats no priority intelligence requirement as the gap of the scope context", () => {
    const spec = PHASE_METRICS.scoping[1];
    const rows = phaseMetricRows(spec, [{ label: "Priority intel requirements", value: 0, unit: "", kind: "fact" }]);
    expect(phaseMetricAction(spec, rows, ALL, true)).toMatchObject({ kind: "gap", count: null, href: "/ctem/cases/configuration?card=intelligence_policy" });
    // A setup page is an administrator's (#6843).
    expect(phaseMetricAction(spec, rows, ALL, false)).toBeNull();
  });
});
