// SPDX-License-Identifier: Apache-2.0

// Gate: one Japanese term per concept (UX round 1 B2 on xtm-one #6702). The asset card of a case, its state
// tooltip and its finding panel say 検出事項 for "finding"; a sentence of the same card never says 検出結果.

import { describe, expect, it } from "vitest";

import ja from "@/i18n/lang/ja.json";

const catalog = ja as Record<string, string>;

describe("ja finding term on the case asset card", () => {
  it.each([
    "Finding state",
    "Press to open the finding.",
    "Finding on this device",
    "No source reports a finding on this device.",
    "{count, plural, one {{shown} asset named only by a finding} other {{shown} assets named only by a finding}}",
  ])("writes %s with 検出事項", (key) => {
    expect(catalog[key]).toContain("検出事項");
    expect(catalog[key]).not.toContain("検出結果");
  });
});
