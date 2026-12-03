// SPDX-License-Identifier: Apache-2.0

// A demo copy reads exactly like production on screen (#3528, Sam, 3 Dec 2026): no "Demo" mark on its
// row, its board card or anywhere a case title is drawn; the `demo` flag stays a backend and filter matter.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const read = (p: string) => readFileSync(new URL(p, import.meta.url), "utf8");

describe("demo copies carry no mark", () => {
  it("draws the Fix column and the board card title without reading the demo flag", () => {
    const list = read("../CtemCases.tsx");
    const board = read("./CasesKanban.tsx");
    for (const source of [list, board]) {
      expect(source).not.toMatch(/CaseDemoBadge|CaseFixTitle/);
      expect(source).not.toMatch(/\bc\.demo\b/);
    }
  });

  it("keeps no demo badge component or catalog key", () => {
    expect(read("./CasesDemoSwitch.tsx")).not.toMatch(/CaseDemoBadge|Demo \(case badge\)/);
    expect(read("../../../i18n/lang/en.json")).not.toContain('"Demo (case badge)"');
  });
});
