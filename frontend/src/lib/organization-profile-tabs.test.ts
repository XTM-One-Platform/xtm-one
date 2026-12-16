// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { FIELD_LABELS } from "./organization-profile";
import {
  PROFILE_CARD_TAB,
  PROFILE_FIELD_CARD,
  PROFILE_TABS,
  PROFILE_TAB_LABELS,
  SETTINGS_PROFILE_TABS,
  FORM_PROFILE_TABS,
  CASES_CONFIGURATION_PATH,
  RETIRED_RISK_PATH,
  changedTabs,
  groupByTab,
  isInventoryTab,
  parseProfileCard,
  parseProfileTab,
  profileCardHref,
  profileFieldHref,
  profileTabOfPath,
  profileTabPath,
  tabOfField,
  tabsOfFields,
} from "./organization-profile-tabs";
import { EXPOSURE_SECTIONS } from "@/pages/settings/OrganizationExposureCards";

/** Coverage of the five tabs (#12329): a new field or card cannot be added without a tab. */
describe("organization profile tabs", () => {
  it("has five tabs, each named in at most three words, one of them drawn by Settings (#5131)", () => {
    expect(PROFILE_TABS).toHaveLength(5);
    expect(SETTINGS_PROFILE_TABS).toEqual(["organization"]);
    // The profile form still edits two tabs: Risk lives on CTEM > Cases > Configuration (Response beside it, #5151).
    expect(FORM_PROFILE_TABS).toEqual(["organization", "risk"]);
    expect(PROFILE_TAB_LABELS.organization).toBe("Organization");
    expect(PROFILE_TAB_LABELS.risk).toBe("Validation & Risk");
    // No Knowledge and sources tab or page any more (#1975): its cards are on the Organization tab.
    expect((PROFILE_TABS as readonly string[]).includes("knowledge")).toBe(false);
    for (const tab of PROFILE_TABS) expect(PROFILE_TAB_LABELS[tab].split(" ").length).toBeLessThanOrEqual(3);
  });

  it("maps every field of the profile contract to exactly one tab", () => {
    for (const path of Object.keys(FIELD_LABELS)) expect(tabOfField(path), path).not.toBeNull();
  });

  it("maps every exposure card, the tracked organizations and the agent context to a tab", () => {
    for (const card of EXPOSURE_SECTIONS) expect(tabOfField(card), card).not.toBeNull();
    expect(PROFILE_CARD_TAB.tracked_organizations).toBe("business");
    // The PIR sources live on the Prioritization policy card since #1938: no imports card on the knowledge tab.
    expect("scheduled_imports" in PROFILE_CARD_TAB).toBe(false);
    expect(PROFILE_CARD_TAB.context_injection).toBe("organization");
    expect(PROFILE_CARD_TAB.identity).toBe("organization");
    expect(PROFILE_CARD_TAB.risk_appetite).toBe("risk");
    expect(PROFILE_CARD_TAB.ticketing_targets).toBe("risk");
  });

  it("puts every tab to use and every field on a known card", () => {
    const used = new Set(Object.values(PROFILE_CARD_TAB));
    expect([...used].sort()).toEqual([...PROFILE_TABS].sort());
    for (const card of Object.values(PROFILE_FIELD_CARD)) expect(card in PROFILE_CARD_TAB, card).toBe(true);
  });

  it("reads a contract path or a form key", () => {
    expect(tabOfField("risk_appetite.approval_threshold")).toBe("risk");
    expect(tabOfField("approval_threshold")).toBe("risk");
    // #5258: the ticket behaviours are no profile field.
    expect(tabOfField("ticketing.project")).toBeNull();
    expect(tabOfField("sector")).toBe("organization");
    // The PIRs are the Intelligence policy's of CTEM > Inventory (#2435).
    expect(tabOfField("pir_ids")).toBe("exposure");
    expect(profileFieldHref("pir_ids")).toBe("/ctem/cases/configuration?card=intelligence_policy");
    expect(tabOfField("accepted_risks")).toBe("exposure");
    expect(PROFILE_FIELD_CARD.accepted_risks).toBe("accepted_risks");
    expect(tabOfField("enterprise_knowledge")).toBe("organization");
    expect(tabOfField("unknown_field")).toBeNull();
  });

  it("parses the tab of the URL, the first tab otherwise", () => {
    expect(parseProfileTab("technology")).toBe("technology");
    expect(parseProfileTab(null)).toBe("organization");
    expect(parseProfileTab("nope")).toBe("organization");
    // The former tabs read as unknown (#797): the first tab.
    expect(parseProfileTab("knowledge")).toBe("organization");
    expect(parseProfileTab("identity")).toBe("organization");
  });

  it("puts the tab in the path, never in the query (#10203)", () => {
    expect(profileTabPath("organization")).toBe("/settings/organization");
    expect(profileTabPath("risk")).toBe("/settings/organization/profile/risk");
    expect(profileTabPath("exposure")).toBe("/settings/organization/profile/exposure");
    expect(profileTabOfPath("/settings/organization/profile/knowledge")).toBe("organization");
    expect(profileTabOfPath("/settings/organization/profile/exposure")).toBe("exposure");
    expect(profileTabOfPath("/settings/organization")).toBe("organization");
    expect(profileTabOfPath("/settings/organization/profile/nope")).toBe("organization");
    for (const tab of PROFILE_TABS) expect(profileTabOfPath(profileTabPath(tab))).toBe(tab);
  });

  it("links a field to its tab and card, never to the bare first tab when the field lives elsewhere", () => {
    expect(profileFieldHref("primary_assets")).toBe("/ctem/inventory/business?card=primary_assets");
    // The technology and exposure cards live on CTEM > Inventory (#1178).
    expect(profileFieldHref("prioritization_policy")).toBe("/ctem/cases/configuration?card=prioritization_policy");
    // Accepted risks is its own card on Validation & Risk (#5511): CTEM Governance's action lands on it.
    expect(profileFieldHref("accepted_risks")).toBe("/ctem/cases/configuration/validation-risk?card=accepted_risks");
    expect(profileFieldHref("assets_exposure")).toBe("/ctem/inventory?card=assets_exposure");
    expect(profileFieldHref("software")).toBe("/ctem/inventory/software?card=software");
    expect(profileFieldHref("tracked_organizations")).toBe("/ctem/inventory/business?card=tracked_organizations");
    expect(profileFieldHref("sector")).toBe("/settings/organization?card=identity");
    // Risk and response moved to CTEM > Cases > Configuration (#5131), split in Risk and Response (#5151).
    expect(profileFieldHref("risk_appetite.approval_threshold")).toBe("/ctem/cases/configuration/validation-risk?card=risk_appetite");
    expect(profileCardHref("ticketing_targets")).toBe("/ctem/cases/configuration/response?card=ticketing_targets");
    expect(RETIRED_RISK_PATH).toBe("/settings/organization/profile/risk");
    expect(profileFieldHref("enterprise_knowledge")).toBe("/settings/organization?card=enterprise_knowledge");
    expect(profileFieldHref("nope")).toBe("/settings/organization");
    // Every field lands on its own Settings tab, or on the CTEM page its card moved to (Inventory, Cases > Configuration).
    for (const field of Object.keys(PROFILE_FIELD_CARD)) {
      const [path] = profileFieldHref(field).split("?");
      const tab = tabOfField(field)!;
      if (tab === "risk") expect(path.startsWith(CASES_CONFIGURATION_PATH), field).toBe(true);
      else if (isInventoryTab(tab)) expect(path.startsWith("/ctem/inventory") || path.startsWith(CASES_CONFIGURATION_PATH), field).toBe(true);
      else expect(profileTabOfPath(path), field).toBe(tab);
    }
  });

  it("parses the card of the URL, null for none or an unknown key", () => {
    expect(parseProfileCard("primary_assets")).toBe("primary_assets");
    expect(parseProfileCard("toString")).toBeNull();
    expect(parseProfileCard("nope")).toBeNull();
    expect(parseProfileCard(null)).toBeNull();
  });

  it("names the tabs a change touches and groups items by tab in tab order", () => {
    expect([...changedTabs({ name: "a", software: [] }, { name: "a", software: [{ product: "x" }] })]).toEqual(["technology"]);
    expect(tabsOfFields(["software", "pir_ids", "size", "currency", "nope"])).toEqual(["organization", "risk", "technology", "exposure"]);
    const groups = groupByTab([{ f: "software" }, { f: "size" }, { f: "nope" }], (item) => item.f);
    expect(groups.map((group) => group.tab)).toEqual(["organization", "technology", null]);
  });
});
