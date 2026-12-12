// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { roleCapabilitiesText } from "@/lib/role-capabilities-text";
import groupDetailSource from "@/pages/GroupDetail.tsx?raw";
import rolesSource from "@/components/groups/GroupRolesSection.tsx?raw";
import assignedSource from "@/components/groups/AssignedItemsSection.tsx?raw";

const t = (key: string) => key;

describe("roleCapabilitiesText (#5157)", () => {
  it("joins the capability labels in the viewer's language, never a literal comma in ja", () => {
    const text = roleCapabilitiesText({ capabilities: ["ctem.signals.view", "ctem.cases.view"] }, t, "ja");
    expect(text).not.toContain(", ");
    expect(text).toContain("、");
  });

  it("uses the locale's conjunction in en", () => {
    const text = roleCapabilitiesText({ capabilities: ["ctem.signals.view", "ctem.cases.view"] }, t, "en");
    expect(text).toMatch(/ and /);
  });

  it("names an empty role", () => {
    expect(roleCapabilitiesText({ capabilities: [] }, t, "en")).toBe("None");
  });
});

describe("group tabs share one assigned-items component (#5157)", () => {
  it("draws the Managers and Roles tabs through AssignedItemsSection, with no hand-made remove row", () => {
    expect(groupDetailSource).toContain("<AssignedItemsSection");
    expect(rolesSource).toContain("<AssignedItemsSection");
    for (const source of [groupDetailSource, rolesSource]) {
      expect(source).not.toMatch(/aria-label=\{t_i18n\("Remove (manager|role)"\)\}/);
    }
  });

  it("keeps ja words whole on the intro and empty-state text of the shared component", () => {
    const keepAll = /<p lang=\{intl\.locale\} className="[^"]*\[word-break:keep-all\][^"]*">\s*\{t_i18n\((text|emptyText)\)\}/g;
    const matched = [...assignedSource.matchAll(keepAll)].map((m) => m[1]).sort();
    expect(matched).toEqual(["emptyText", "text"]);
  });

  it("gives the built-in badges a context key (es gender agreement)", () => {
    expect(groupDetailSource).toContain('t_i18n("Built-in (group)")');
    expect(rolesSource).toContain('t_i18n("Built-in (role)")');
  });
});
