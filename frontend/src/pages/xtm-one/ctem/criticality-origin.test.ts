// SPDX-License-Identifier: Apache-2.0

/** #7355: where the criticality of an asset comes from, and which of a person's and a source's applies. */

import { describe, expect, it } from "vitest";
import { createIntl } from "react-intl";

import type { AssetRecord, CanonicalAssetDetail } from "@/hooks/api/useInventoryApi";
import en from "@/i18n/lang/en.json";
import { assetCriticality, criticalityLines, groupLevel, noLevelLine, recordCriticality } from "./criticality-origin";

const intl = createIntl({ locale: "en-us", messages: en as Record<string, string> });
const t = (id: string, values?: Record<string, string | number>) => intl.formatMessage({ id }, values);
const DERIVED = { declared: "low", criterion: "availability", primary_assets: ["Payments"], primary_assets_total: 1 };

function record(over: Partial<AssetRecord>): AssetRecord {
  return { source: "intune", criticality: "unknown", ...over } as AssetRecord;
}
const ofRecord = (over: Partial<AssetRecord>) => criticalityLines(recordCriticality(record(over)), t, "en-us");
const ofAsset = (criticality: CanonicalAssetDetail["fields"][string]) => criticalityLines(assetCriticality({ criticality }), t, "en-us");
const typed = (criticality: string, source_criticality: string) => ({ criticality, source_criticality, tags: [] });

describe("the origin of a criticality", () => {
  it("says a person set it, alone or as the source does", () => {
    expect(ofRecord({ criticality: "high", set_by_person: typed("high", "unknown") })).toEqual(["Set by a person"]);
    expect(ofRecord({ criticality: "high", set_by_person: typed("high", "high") })).toEqual(["Set by a person, and sent by Microsoft Intune"]);
    expect(ofRecord({ source: "manual", criticality: "low" })).toEqual(["Set by a person"]);
  });

  it("says which of the two applies", () => {
    expect(ofRecord({ criticality: "high", set_by_person: typed("high", "low") })).toHaveLength(2);
    const kept = ofRecord({ source: "opencrq", criticality: "low", set_by_person: typed("very_high", "low") });
    expect(kept[0]).toBe("Sent by OpenCRQ");
    expect(kept[1]).toContain("set by a person, does not apply");
  });

  it("names a derived level that applies over a person's, on the record and on the asset", () => {
    const lines = ["Derived from the availability need of Payments", "Very high, set by a person, does not apply"];
    expect(ofRecord({ source: "opencrq", criticality: "high", criticality_derived: DERIVED, set_by_person: typed("very_high", "high") })).toEqual(lines);
    const candidates = [
      { source: "manual", external_id: "x-1", value: "very_high" },
      { source: "opencrq", external_id: "x-1", value: "high" },
    ];
    expect(ofAsset({ value: "high", source: "opencrq", derived: DERIVED, candidates })).toEqual(lines);
  });

  it("keeps the reason of a derived level", () => {
    expect(ofRecord({ source: "opencrq", criticality: "high", criticality_derived: DERIVED })).toEqual(["Derived from the availability need of Payments"]);
  });

  it("says nothing of a level nothing gives", () => {
    expect(ofRecord({})).toEqual([]);
    expect(ofAsset({ value: "unknown", source: "intune" })).toEqual([]);
  });

  it("reads the same words from the asset, whose records each give a value", () => {
    // The shape `GET /inventory/assets/{id}` answers: one candidate per record, a person's apart.
    const given = (...values: [string, string][]) => values.map(([source, value]) => ({ source, external_id: "x-1", value }));
    expect(ofAsset({ value: "high", source: "manual", candidates: given(["intune", "unknown"], ["manual", "high"]) })).toEqual(["Set by a person"]);
    expect(ofAsset({ value: "high", source: "manual", candidates: given(["intune", "low"], ["manual", "high"]) })).toEqual([
      "Set by a person",
      "Microsoft Intune sends Low, which does not apply",
    ]);
    expect(ofAsset({ value: "low", source: "opencrq", candidates: given(["intune", "medium"], ["manual", "high"], ["opencrq", "low"]) })).toEqual([
      "Sent by OpenCRQ",
      "High, set by a person, does not apply",
    ]);
    expect(ofAsset({ value: "low", source: "intune" })).toEqual(["Sent by Microsoft Intune"]);
  });
});

describe("an asset without a criticality", () => {
  const groups = [
    { id: "1", name: "Lab", source: "manual", criticality: "low" },
    { id: "2", name: "Payments", source: "manual", criticality: "very_high" },
    { id: "3", name: "Other", source: "manual", criticality: "unknown" },
  ];

  it("takes the highest its groups give", () => {
    expect(groupLevel(groups)).toEqual({ level: "very_high", group: "Payments" });
    expect(groupLevel([groups[2]])).toBeUndefined();
    expect(noLevelLine(record({ groups }), t)).toContain("from the asset group Payments");
  });

  it("names the source that sends none, and says the one typed is kept", () => {
    expect(noLevelLine(record({}), t)).toBe("Microsoft Intune sends no criticality. The one you set is kept at each sync.");
  });
});
