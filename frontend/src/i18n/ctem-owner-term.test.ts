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

// Routing strings that name the CTEM owner without the words (UX round 4 B1 and B2 on xtm-one #5594): the default
// case owner and the Case owner routing card. They may say "responsable" / "担当者" without "CTEM", never the
// asset owner's word.
const ROUTING_KEYS = [
  "Default case owner",
  "Default case owner saved. Open cases routed by a fallback move at the next case sweep.",
  "Default case owner was not saved",
  "Case owner routing",
  "A new CTEM case takes the owner of the first step that finds one, in this order. A case a person assigned keeps its owner.",
  "{person, plural, =0 {No open case was assigned by a person.} one {# open case was assigned by a person.} other {# open cases were assigned by a person.}} {other, plural, =0 {Every other open case has a routed owner.} one {# open case has no routed owner.} other {# open cases have no routed owner.}}",
];

describe("CTEM owner term", () => {
  it("has CTEM owner strings to check", () => {
    expect(ctemOwnerKeys.length).toBeGreaterThan(10);
  });

  for (const [locale, { catalog, word, term }] of Object.entries(ASSET_OWNER_WORD)) {
    it(`never writes the asset owner word in a ${locale} CTEM owner string`, () => {
      const offenders = ctemOwnerKeys.filter((key) => word.test(catalog[key] ?? ""));
      expect(offenders).toEqual([]);
    });

    it(`never writes the asset owner word in a ${locale} case routing string`, () => {
      const offenders = ROUTING_KEYS.filter((key) => !(key in catalog) || word.test(catalog[key]));
      expect(offenders).toEqual([]);
    });

    it(`names the CTEM owner as ${term.source} in ${locale}`, () => {
      const missing = ctemOwnerKeys.filter((key) => !term.test(catalog[key] ?? ""));
      expect(missing).toEqual([]);
    });
  }
});
