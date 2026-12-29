// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { caseAssetsSort, openCaseAssets } from "./case-open-assets";

const CASE = { state: "remediating", remediation_kind: "restore_coverage", asset_count: 29, asset_count_source: "issues", open_asset_count: 2 } as const;

describe("the Assets column of the cases list (#7240)", () => {
  it("counts and sorts by the devices still open on an open case", () => {
    expect(openCaseAssets(CASE)).toBe(2);
    expect(caseAssetsSort(CASE)).toBe(2);
    expect(caseAssetsSort({ ...CASE, open_asset_count: 0 })).toBe(0);
  });

  it.each([
    ["a closed case", { state: "resolved" as const, open_asset_count: 0 }],
    ["a patch case", { remediation_kind: "patch" }],
    ["an upgrade case", { remediation_kind: "upgrade" }],
    ["a count the inventory gave", { asset_count_source: "inventory", open_asset_count: 0 }],
    ["issues this reader cannot read", { open_asset_count: null }],
    ["an older API", { open_asset_count: undefined }],
  ])("keeps the count of the case on %s", (_name, over) => {
    expect(openCaseAssets({ ...CASE, ...over })).toBeNull();
    expect(caseAssetsSort({ ...CASE, ...over })).toBe(29);
  });
});
