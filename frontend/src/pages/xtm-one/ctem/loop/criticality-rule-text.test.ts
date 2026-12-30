// SPDX-License-Identifier: Apache-2.0

/** The criticality rule of the exposure policy in words (#7389), and the records written before it. */
import { describe, expect, it } from "vitest";

import type { CtemDecisionRecord } from "@/hooks/api/useCtemSignalsApi";
import { recheckNote } from "@/lib/signals-recheck-note";
import { criticalityFigure, decisionSentence, nextStepSentence } from "./DecisionReason";
import { criticalityComparison } from "./criticality-rule-text";

/** The English text with its values, as the catalog keys read ("High (criticality)" draws "High"). */
const t = (id: string, values?: Record<string, string | number>) =>
  id.replace(/\{(\w+)\}/g, (_, key: string) => String(values?.[key] ?? `{${key}}`)).replace(/ \(criticality\)/g, "");

const RULE = { combination: "either", asset_minimum: "high", primary_asset_minimum: "medium", primary_assets_configured: true };
const held = (params: Record<string, string | boolean | null>, code = "below_scope_threshold"): CtemDecisionRecord => ({
  outcome: "watchlist",
  reason_code: code,
  reason_params: { threshold: "high", ...RULE, ...params },
});

describe("the reason of the criticality rule", () => {
  it.each([
    [{ asset: "medium", primary_asset: null, criticality: "medium" }, "Asset criticality Medium, below High. No primary asset linked."],
    [{ asset: "medium", primary_asset: "low", criticality: "medium" }, "Asset criticality Medium, below High. Primary asset criticality Low, below Medium."],
    [
      { asset: "critical", primary_asset: "low", criticality: "critical", combination: "both" },
      "Asset criticality Critical, at or above High. Primary asset criticality Low, below Medium.",
    ],
    [
      { asset: "critical", primary_asset: "critical", criticality: "critical", combination: "both" },
      "Asset criticality Critical, at or above High. Primary asset criticality Critical, at or above Medium. No single asset meets both minimums.",
    ],
    [
      { asset: "low", primary_asset: "critical", criticality: "critical", combination: "asset_first" },
      "Asset criticality Low, below High. The asset's own level decides before its primary asset.",
    ],
    [{ asset: "low", primary_asset: null, criticality: "low", primary_assets_configured: false }, "Asset criticality Low, below High."],
    [{ asset: "low", primary_asset: null, criticality: "low", primary_asset_minimum: null, combination: "both" }, "Asset criticality Low, below High."],
  ])("names what each side lacks: %o", (params, sentence) => {
    expect(decisionSentence(held(params), t)).toBe(sentence);
  });

  it("says an unknown criticality and what would let the signal in", () => {
    const unknown = held({ asset: null, primary_asset: null }, "criticality_unknown");
    expect(decisionSentence(unknown, t)).toBe("Asset criticality unknown. No primary asset linked.");
    expect(nextStepSentence(unknown, t)).toBe("Becomes a case if its asset reaches High, or supports a primary asset at Medium or above");
  });

  it.each([
    ["both", "low", "Becomes a case if one asset reaches High and supports a primary asset at Medium or above"],
    ["asset_first", "low", "Becomes a case if the criticality of its asset reaches High"],
    ["asset_first", null, "Becomes a case if its asset reaches High, or supports a primary asset at Medium or above"],
  ])("follows the combination %s, own %s", (combination, asset, next) => {
    expect(nextStepSentence(held({ combination, asset, primary_asset: asset ? null : "low", criticality: "low" }), t)).toBe(next);
  });

  it("keeps the sentence of a level no asset gave, and of a record written before the rule", () => {
    expect(decisionSentence(held({ asset: null, primary_asset: null, criticality: "low" }), t)).toBe("Criticality Low below the scope threshold High");
    const before: CtemDecisionRecord = { outcome: "watchlist", reason_code: "primary_asset_below_policy", reason_params: { minimum: "medium" } };
    expect(decisionSentence(before, t)).toBe("No primary asset at or above Medium");
    expect(nextStepSentence(before, t)).toBe("Becomes a case if a primary asset at or above Medium holds it");
    const threshold: CtemDecisionRecord = { outcome: "watchlist", reason_code: "below_scope_threshold", reason_params: { criticality: "low", threshold: "high" } };
    expect(decisionSentence(threshold, t)).toBe("Criticality Low below the scope threshold High");
  });
});

describe("the levels of the criticality rule", () => {
  it("draws the side that let the signal in, both when it was held", () => {
    const check = { ...RULE, asset: "low", primary_asset: "critical" };
    expect(criticalityComparison({ ...check, decided_by: "primary_asset" }, t)).toBe("Primary asset: Critical ≥ Medium");
    expect(criticalityComparison({ ...check, primary_asset: null, decided_by: null }, t)).toBe("Asset: Low < High · Primary asset: none linked");
    expect(criticalityComparison({ rule: "cvss_min", value: 7 }, t)).toBeNull();
  });

  it("never says a level is below a threshold it reaches", () => {
    expect(criticalityFigure({ criticality: "critical", threshold: "high", criticality_met: false }, t)).toEqual({ value: "Critical" });
    expect(criticalityFigure({ criticality: "low", threshold: "high", criticality_met: false }, t)).toEqual({ value: "Low", caption: "< High" });
    expect(criticalityFigure({ criticality: "critical", threshold: "high" }, t)).toEqual({ value: "Critical", caption: "≥ High" });
  });
});

describe("what a policy save says of the held signals", () => {
  const figure = (count: number) => String(count);
  it("counts them, says a floor past the limit, and nothing when none is held", () => {
    expect(recheckNote(0, t, figure, "policy")).toBe("");
    expect(recheckNote(null, t, figure, "policy")).toBe("The signals on the watchlist for their criticality will be checked again.");
    expect(recheckNote(10_001, t, figure, "policy")).toMatch(/^More than 10000 signals/);
  });
});
