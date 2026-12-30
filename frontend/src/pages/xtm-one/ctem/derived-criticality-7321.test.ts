// SPDX-License-Identifier: Apache-2.0

/** #7321: a criticality its source derived says so, with the security need and the primary assets behind it. */

import { createIntl } from "react-intl";
import { describe, expect, it, test } from "vitest";

import type { DerivedCriticality } from "@/hooks/api/useInventoryApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";

import { derivedCriticalityLine } from "./criticality-origin";

const CATALOGS = { "en-us": en, "fr-fr": fr, "es-es": es, "ja-jp": ja } as const;
type Locale = keyof typeof CATALOGS;

/** The line as the page shows it: the shipped catalog of the language, through the real message formatter. */
const line = (derived: DerivedCriticality | null | undefined, locale: Locale = "en-us"): string => {
  const intl = createIntl({ locale, messages: CATALOGS[locale] as Record<string, string> });
  return derivedCriticalityLine(derived, (id, values) => intl.formatMessage({ id }, values), locale);
};

const derived = (over: Partial<DerivedCriticality> = {}): DerivedCriticality => ({
  declared: "unknown",
  criterion: "availability",
  primary_assets: ["Payments"],
  primary_assets_total: 1,
  ...over,
});

describe("derivedCriticalityLine", () => {
  it("says nothing of a declared or typed level", () => {
    expect(line(undefined)).toBe("");
    expect(line(null)).toBe("");
  });

  it("names the security need and the primary asset", () => {
    expect(line(derived())).toBe("Derived from the availability need of Payments");
    expect(line(derived({ criterion: "integrity" }))).toBe("Derived from the integrity need of Payments");
  });

  // UX round 1 B1: the names and the count are one list, joined the way each language joins it.
  test.each<[Locale, string]>([
    ["en-us", "Derived from the availability need of CRM and HR"],
    ["fr-fr", "Dérivée du besoin de disponibilité de CRM et HR"],
    ["es-es", "Derivada de la necesidad de disponibilidad de CRM y HR"],
    ["ja-jp", "CRM、HRの可用性要件から派生"],
  ])("joins two primary assets in %s", (locale, expected) => {
    expect(line(derived({ primary_assets: ["CRM", "HR"], primary_assets_total: 2 }), locale)).toBe(expected);
  });

  test.each<[Locale, string]>([
    ["en-us", "Derived from the availability need of CRM, HR, and 28 more"],
    ["fr-fr", "Dérivée du besoin de disponibilité de CRM, HR et 28 autres"],
    ["es-es", "Derivada de la necesidad de disponibilidad de CRM, HR y 28 más"],
    ["ja-jp", "CRM、HR、ほか 28 件の可用性要件から派生"],
  ])("names two primary assets and counts the others in %s", (locale, expected) => {
    expect(line(derived({ primary_assets: ["CRM", "HR", "Payments"], primary_assets_total: 30 }), locale)).toBe(expected);
  });

  it("still says derived when the source names no need or no primary asset", () => {
    expect(line(derived({ criterion: "" }))).toBe("Derived");
    expect(line(derived({ primary_assets: [], primary_assets_total: 0 }))).toBe("Derived");
  });
});
