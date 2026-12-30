// SPDX-License-Identifier: Apache-2.0

/** #7321: a criticality its source derived says so, with the security need and the primary assets behind it. */

import { describe, expect, it } from "vitest";

import type { DerivedCriticality } from "@/hooks/api/useInventoryApi";

import { derivedCriticalityLine } from "./AssetOverview";

const t = (text: string, values?: Record<string, string | number>): string =>
  text
    .replace("{names}", String(values?.names ?? ""))
    .replace("{count, plural, one {# more} other {# more}}", `${values?.count} more`);

const derived = (over: Partial<DerivedCriticality> = {}): DerivedCriticality => ({
  declared: "unknown",
  criterion: "availability",
  primary_assets: ["Payments"],
  primary_assets_total: 1,
  ...over,
});

describe("derivedCriticalityLine", () => {
  it("says nothing of a declared or typed level", () => {
    expect(derivedCriticalityLine(undefined, t)).toBe("");
    expect(derivedCriticalityLine(null, t)).toBe("");
  });

  it("names the security need and the primary asset", () => {
    expect(derivedCriticalityLine(derived(), t)).toBe("Derived from the availability need of Payments");
    expect(derivedCriticalityLine(derived({ criterion: "integrity" }), t)).toBe("Derived from the integrity need of Payments");
  });

  it("names two primary assets and counts the others", () => {
    const line = derivedCriticalityLine(derived({ primary_assets: ["CRM", "HR", "Payments"], primary_assets_total: 30 }), t);
    expect(line).toBe("Derived from the availability need of CRM, HR and 28 more");
  });

  it("still says derived when the source names no need or no primary asset", () => {
    expect(derivedCriticalityLine(derived({ criterion: "" }), t)).toBe("Derived");
    expect(derivedCriticalityLine(derived({ primary_assets: [], primary_assets_total: 0 }), t)).toBe("Derived");
  });
});
