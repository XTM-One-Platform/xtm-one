// Gate: one Japanese term per concept. On the signals Destinations cards the
// error line says インテグレーション, so the link right under it says
// インテグレーションを開く too, never 統合を開く (UX round 2 of xtm-one #4816,
// a repeat of round 1 B5).

import { describe, expect, it } from "vitest";

import ja from "@/i18n/lang/ja.json";

const catalog = ja as Record<string, string>;

describe("ja integration term", () => {
  it.each(["Open Integrations", "Open the integration"])("writes %s with インテグレーション", (key) => {
    expect(catalog[key]).toBe("インテグレーションを開く");
  });
});
