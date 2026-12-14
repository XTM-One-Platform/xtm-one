// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { pickedValueCount, withPickedValues, type ListFacet } from "./ListFacetSidebar";

const facet = (key: string): ListFacet => ({ key, label: key, valueLabel: (v) => v });

describe("the Software and Asset groups filter panel (#5261)", () => {
  it("keeps a picked value the counts no longer hold at 0, so the pick can be undone", () => {
    expect(withPickedValues([{ value: "manual", count: 3 }], ["manual", "openaev"])).toEqual([
      { value: "manual", count: 3 },
      { value: "openaev", count: 0 },
    ]);
  });

  it("counts every picked value across the facets for the Filters badge", () => {
    expect(pickedValueCount([facet("type"), facet("origin"), facet("source")], { type: ["saas", "library"], origin: ["manual"] })).toBe(3);
    expect(pickedValueCount([facet("source")], {})).toBe(0);
  });
});
