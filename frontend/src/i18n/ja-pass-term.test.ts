// Gate: one Japanese term per concept. A scheduled "pass" is スキャン in the ja
// catalog, never パス: パス is the CTEM trigger path, and "Pass not set up" read
// "path not set up" next to the trigger paths a source feeds (UX round 4 of
// xtm-one #4760).

import { describe, expect, it } from "vitest";

import ja from "@/i18n/lang/ja.json";

const PASS_KEY = /\bpass(es)?\b/i;

describe("ja pass term", () => {
  it("writes pass as スキャン, never パス", () => {
    const offenders = Object.entries(ja as Record<string, string>)
      .filter(([key, value]) => PASS_KEY.test(key) && !/\bpath/i.test(key) && value.includes("パス"))
      .filter(([key]) => !/password|passkey|bypass|compass/i.test(key))
      .map(([key]) => key);
    expect(offenders).toEqual([]);
  });

  it("reads Pass not set up as スキャン未設定", () => {
    expect((ja as Record<string, string>)["Pass not set up"]).toBe("スキャン未設定");
  });
});
