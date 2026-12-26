// SPDX-License-Identifier: Apache-2.0

// Gate: one term per language for the "fixed version" of a product (UX round 3 B1 on xtm-one #6702). The Assets card of
// a case prints the column, its title line and its added-assets sentence together, so every string that says "fixed
// version" uses the column's word. The strings that say "the fix" name another concept and are not read here.

import { describe, expect, it } from "vitest";

import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";

const ADDED_ASSETS =
  "{count, plural, one {{shown} asset the inventory shows below the fixed version} other {{shown} assets the inventory shows below the fixed version}}";

/** "Pin a fixed version" of a repository: a version that does not move, not the one that holds a fix. */
const OTHER_SENSE = /pin a fixed version/;

describe.each([
  { lang: "fr", catalog: fr as Record<string, string>, term: /versions? correctives?/i },
  { lang: "es", catalog: es as Record<string, string>, term: /versi(?:ón|ones) corregidas?/i },
  { lang: "ja", catalog: ja as Record<string, string>, term: /修正バージョン/ },
])("fixed version term in $lang", ({ catalog, term }) => {
  const keys = Object.keys(catalog).filter((key) => /fixed versions?\b/i.test(key) && !OTHER_SENSE.test(key));

  it("reads the column and the added-assets sentence", () => {
    expect(keys).toEqual(expect.arrayContaining(["Fixed version", ADDED_ASSETS]));
  });

  it("writes every string with the column's word", () => {
    expect(catalog["Fixed version"]).toMatch(term);
    expect(keys.filter((key) => !term.test(catalog[key]))).toEqual([]);
  });
});

describe("the words the fixed version no longer takes", () => {
  it("leaves no second French or Japanese word for it", () => {
    const named = (catalog: Record<string, string>, old: RegExp) =>
      Object.keys(catalog).filter((key) => /fixed versions?\b/i.test(key) && old.test(catalog[key]));
    expect(named(fr, /versions? corrigées?/i)).toEqual([]);
    expect(named(ja, /修正版/)).toEqual([]);
  });
});
