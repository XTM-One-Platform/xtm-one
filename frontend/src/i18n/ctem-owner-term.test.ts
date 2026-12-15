// SPDX-License-Identifier: Apache-2.0

// Gate: one term per concept (#5583, UX round 3 B1 on xtm-one #5594). The CTEM owner routes cases;
// the asset owner is only the accountable person or group. A CTEM owner string never uses the asset
// owner's word: fr "Responsable CTEM", es "Responsable CTEM", ja "CTEM 担当者".

import { describe, expect, it } from "vitest";

import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";

const ASSET_OWNER_WORD: Record<string, { catalog: Record<string, string>; word: RegExp; term: RegExp }> = {
  fr: { catalog: fr as Record<string, string>, word: /propriétaire/i, term: /responsables? CTEM/i },
  es: { catalog: es as Record<string, string>, word: /propietario/i, term: /responsables? CTEM/i },
  ja: { catalog: ja as Record<string, string>, word: /所有者/, term: /CTEM 担当者/ },
};

const ctemOwnerKeys = Object.keys(en as Record<string, string>).filter((key) => key.includes("CTEM owner"));

describe("CTEM owner term", () => {
  it("has CTEM owner strings to check", () => {
    expect(ctemOwnerKeys.length).toBeGreaterThan(10);
  });

  for (const [locale, { catalog, word, term }] of Object.entries(ASSET_OWNER_WORD)) {
    it(`never writes the asset owner word in a ${locale} CTEM owner string`, () => {
      const offenders = ctemOwnerKeys.filter((key) => word.test(catalog[key] ?? ""));
      expect(offenders).toEqual([]);
    });

    it(`names the CTEM owner as ${term.source} in ${locale}`, () => {
      const missing = ctemOwnerKeys.filter((key) => !term.test(catalog[key] ?? ""));
      expect(missing).toEqual([]);
    });
  }
});
