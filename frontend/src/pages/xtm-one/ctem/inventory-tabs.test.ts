// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { CASES_CONFIGURATION_PATH, CASES_RESPONSE_PATH, CASES_VALIDATION_RISK_PATH, INVENTORY_CARD_PATH, PROFILE_CARD_TAB, isInventoryTab, profileFieldHref, type ProfileCard } from "@/lib/organization-profile-tabs";
import { EXPOSURE_TAB_CARDS, INVENTORY_TABS, RETIRED_TABS } from "./inventory-tabs";
import { INVENTORY_PATH } from "./inventory";

/** The tab key a CTEM > Inventory path names: the bare path is the first tab. */
function tabOfPath(path: string): string | null {
  if (path === INVENTORY_PATH) return INVENTORY_TABS[0].key;
  const prefix = `${INVENTORY_PATH}/`;
  if (!path.startsWith(prefix)) return null;
  // A retired tab (#1495: tech-stack) redirects to the tab that replaced it.
  const tab = path.slice(prefix.length);
  return RETIRED_TABS[tab] ?? tab;
}

/** The pages of CTEM > Cases > Configuration (#5131, #5151, #5511): Exposure policy, the bare path, Validation & Risk and Response. */
const CASES_CONFIGURATION_PAGES = new Set([CASES_CONFIGURATION_PATH, CASES_VALIDATION_RISK_PATH, CASES_RESPONSE_PATH]);

/** #1511: no profile card that moved to a CTEM page is reachable by URL only. */
describe("CTEM > Inventory tabs", () => {
  const drawn = new Set<string>(INVENTORY_TABS.map((tab) => tab.key));
  const ctemCards = (Object.keys(PROFILE_CARD_TAB) as ProfileCard[]).filter((card) => isInventoryTab(PROFILE_CARD_TAB[card]));

  it("lands every CTEM card on a tab the Inventory draws or on a Cases configuration tab", () => {
    for (const card of ctemCards) {
      const path = INVENTORY_CARD_PATH[card];
      expect(path, card).toBeDefined();
      expect(drawn.has(tabOfPath(path!) ?? "") || CASES_CONFIGURATION_PAGES.has(path!), `${card} -> ${path}`).toBe(true);
    }
  });

  it("draws no Exposure policy tab any more: its cards are the Exposure policy tab of Cases > Configuration (#5131)", () => {
    expect(drawn.has("exposure")).toBe(false);
    for (const card of EXPOSURE_TAB_CARDS) expect(INVENTORY_CARD_PATH[card]).toBe(CASES_CONFIGURATION_PATH);
    expect(profileFieldHref("owned_domains")).toBe("/ctem/cases/configuration?card=outside_lens");
    expect(profileFieldHref("address_ranges")).toBe("/ctem/cases/configuration?card=outside_lens");
  });
});
