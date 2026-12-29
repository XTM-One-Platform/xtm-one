// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { caseAssetsCell, caseAssetsSort } from "./case-open-assets";

const t = (key: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((text, [k, v]) => text.replace(`{${k}}`, String(v)), key);
const cell = (c: Parameters<typeof caseAssetsCell>[0]) => caseAssetsCell(c, t, (n) => (n === null ? "-" : String(n)));

const CASE = { state: "remediating", remediation_kind: "restore_coverage", asset_count: 29, asset_count_source: "issues", open_asset_count: 2 } as const;

describe("the Assets column of the cases list (#7240)", () => {
  it("shows and sorts by the devices still open on an open case", () => {
    expect(cell(CASE)).toBe("2 of 29");
    expect(caseAssetsSort(CASE)).toBe(2);
    expect(cell({ ...CASE, open_asset_count: 0 })).toBe("0 of 29");
  });

  it("shows one number while every device is open", () => {
    expect(cell({ ...CASE, open_asset_count: 29 })).toBe("29");
  });

  it.each([
    ["a closed case", { state: "resolved" as const, open_asset_count: 0 }],
    ["a patch case", { remediation_kind: "patch" }],
    ["an upgrade case", { remediation_kind: "upgrade" }],
    ["a count the inventory gave", { asset_count_source: "inventory", open_asset_count: 0 }],
    ["issues this reader cannot read", { open_asset_count: null }],
    ["an older API", { open_asset_count: undefined }],
  ])("keeps the count of the case on %s", (_name, over) => {
    expect(cell({ ...CASE, ...over })).toBe("29");
    expect(caseAssetsSort({ ...CASE, ...over })).toBe(29);
  });
});
