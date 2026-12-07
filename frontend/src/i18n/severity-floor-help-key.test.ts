// Gate (#4125 UX r2 B1): the help line and the info bubble of the
// "Vulnerability severity minimum" policy field name the recommended value
// with the same word the select shows for it ("High (severity)"), so fr and
// es never point at a masculine form the list does not contain.

import { describe, expect, it } from "vitest";

import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";

const HELP = "A code flaw or a new vulnerability below it goes to the watchlist. Recommended: High.";
const INFO =
  "The severity the source gives a code flaw or a new vulnerability, else the one its CVSS gives: low, medium, high or critical. Example: High keeps a high Dependabot alert and watches a low one, whatever the criticality of its asset. A known exploited vulnerability, or one whose EPSS reaches the EPSS minimum, passes it. Read by the CTEM scope gate.";
const OPTION = "High (severity)";

const CATALOGS: Record<string, Record<string, string>> = { en, es, fr, ja };

describe("the severity floor help", () => {
  it.each(Object.keys(CATALOGS))("names the recommended value as the select shows it (%s)", (locale) => {
    const catalog = CATALOGS[locale];
    const option = catalog[OPTION];
    expect(option).toBeTruthy();
    expect(catalog[HELP]).toContain(option);
    expect(catalog[INFO]).toContain(option);
  });

  it("uses the feminine form in fr and es", () => {
    expect(fr[HELP as keyof typeof fr]).toMatch(/Élevée\.$/);
    expect(fr[INFO as keyof typeof fr]).toContain("Élevée garde");
    expect(es[HELP as keyof typeof es]).toMatch(/Alta\.$/);
    expect(es[INFO as keyof typeof es]).toContain("Alta mantiene");
  });
});
