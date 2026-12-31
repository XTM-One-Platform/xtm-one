// SPDX-License-Identifier: Apache-2.0

// One term per concept in Japanese on the findings destinations (#5136, UX round 1 on #5143): a finding is 検出事項 on every
// string of this card and its dialog, never 検出結果, and a zero line opens with 該当なし, never 見つかりません.

import { describe, expect, it } from "vitest";

import catalog from "@/i18n/lang/ja.json";

import parts from "./DestinationCardParts.tsx?raw";
import tab from "./SignalsDestinationsTab.tsx?raw";
import labels from "./destination-labels.ts?raw";

// The card, its parts and the labels they share (#5267 split them in three files).
const source = [tab, parts, labels].join("\n");

const ja = catalog as Record<string, string>;

// Every string literal of the component that is a catalog key: the t_i18n calls and the @i18n-keys maps alike.
const keys = [...source.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((match) => JSON.parse(`"${match[1]}"`) as string).filter((key) => key in ja);

describe("the Japanese copy of the findings destinations", () => {
  it("reads the component's catalog keys", () => {
    expect(keys).toContain("Which findings");
    expect(keys).toContain("Nothing found: no source has written an open finding yet. Check the source syncs in CTEM > Inventory > Configuration.");
  });

  it("calls a finding 検出事項, never 検出結果", () => {
    expect(keys.filter((key) => ja[key].includes("検出結果"))).toEqual([]);
  });

  it("opens every zero line with 該当なし", () => {
    const zeros = keys.filter((key) => key.startsWith("Nothing found:"));
    expect(zeros.length).toBeGreaterThan(0);
    expect(zeros.filter((key) => !ja[key].startsWith("該当なし"))).toEqual([]);
  });
});
