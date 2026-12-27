// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { ownerBasisSentences, owningTeam } from "./case-owner-why";

// The ICU message is the key; this stub fills the plain placeholders, enough to read which sentence is chosen.
const t = (key: string, values?: Record<string, string | number>) =>
  key.replace(/\{(\w+)\}/g, (_, k: string) => String(values?.[k] ?? `{${k}}`));

describe("ownerBasisSentences (#2571)", () => {
  it("words an asset group owner with its share of the devices of the case, never called affected (#6724)", () => {
    const [s] = ownerBasisSentences({ kind: "asset_group", name: "All MacOS x86_64", assets: 12, affected: 15 }, t);
    expect(s).toContain("All MacOS x86_64");
    expect(s).toContain("holds 12 of the");
    expect(s).toMatch(/devices\}\} of the case\.$/);
    expect(s).not.toMatch(/affected asset/);
  });

  it("words an asset group owner without the total when the API has none", () => {
    const [s] = ownerBasisSentences({ kind: "asset_group", name: "DNS", assets: 2, affected: null }, t);
    expect(s).toMatch(/^Owner of the asset group DNS, which holds \{assets, plural/);
  });

  it("words an owner set on the assets themselves (#5148)", () => {
    const [s] = ownerBasisSentences({ kind: "asset", assets: 3, affected: 5 }, t);
    expect(s).toMatch(/^Set as the owner of 3 of the \{affected, plural/);
    const [one] = ownerBasisSentences({ kind: "asset", assets: 1, affected: null }, t);
    expect(one).toMatch(/^Set as the owner of \{assets, plural, one \{# device\}/);
  });

  it("names the primary asset", () => {
    expect(ownerBasisSentences({ kind: "primary_asset", name: "customer portal" }, t)[0]).toContain("customer portal");
  });

  it("tells where to set owners on every fallback, never on a person's choice", () => {
    const hint = "Set an owner on the asset groups in Inventory to route cases to the teams that fix them.";
    expect(ownerBasisSentences({ kind: "default" }, t)).toContain(hint);
    expect(ownerBasisSentences({ kind: "kept" }, t)).toContain(hint);
    const decider = ownerBasisSentences({ kind: "decider", source: "administrator", candidates: 3 }, t);
    expect(decider[0]).toContain("an administrator");
    expect(decider).toHaveLength(3);
    expect(decider[decider.length - 1]).toBe(hint);
    expect(ownerBasisSentences({ kind: "decider", source: "decide_group", candidates: 1 }, t)).toHaveLength(2);
    expect(ownerBasisSentences({ kind: "person" }, t)).toEqual(["Set by a person."]);
  });
});

describe("the owning team (#2586)", () => {
  const team = { id: "g-1", name: "Payments team" };
  const group = { kind: "asset_group" as const, name: "Payments servers", assets: 8, affected: 10, team };

  it("is the basis team while the case still belongs to it", () => {
    expect(owningTeam(group, "g-1")).toEqual(team);
    expect(owningTeam({ kind: "primary_asset", name: "portal", team }, "g-1")).toEqual(team);
    expect(owningTeam({ kind: "asset", assets: 2, affected: 4, team }, "g-1")).toEqual(team);
  });

  it("is none once the owner was set by hand or the basis names another team", () => {
    expect(owningTeam(group, null)).toBeNull();
    expect(owningTeam(group, "g-2")).toBeNull();
    expect(owningTeam({ kind: "person" }, "g-1")).toBeNull();
    expect(owningTeam(null, "g-1")).toBeNull();
  });

  it("names a team owner by its live group name whatever the basis (#5271)", () => {
    expect(owningTeam({ kind: "person" }, "g-1", "CTEM Operators")).toEqual({ id: "g-1", name: "CTEM Operators" });
    expect(owningTeam(null, "g-1", "CTEM Operators")).toEqual({ id: "g-1", name: "CTEM Operators" });
    expect(owningTeam(group, null, "CTEM Operators")).toBeNull();
  });

  it("is the team a person gave the case to by hand (#5246), worded for the team alone (#5271)", () => {
    const byHand = { kind: "person" as const, team };
    expect(owningTeam(byHand, "g-1")).toEqual(team);
    expect(owningTeam(byHand, null)).toBeNull();
    const sentences = ownerBasisSentences(byHand, t, team);
    expect(sentences).toEqual(["A person gave this case to the team Payments team."]);
    expect(ownerBasisSentences(byHand, t, null)).toEqual(["Set by a person."]);
  });

  it("words the team as the owner, with no lead line (#5271)", () => {
    const sentences = ownerBasisSentences(group, t, team);
    expect(sentences[0]).toContain("The team Payments team owns the asset group Payments servers");
    expect(sentences).toHaveLength(1);
    const primary = ownerBasisSentences({ kind: "primary_asset", name: "portal", team }, t, team);
    expect(primary[0]).toContain("The team Payments team is accountable for the primary asset portal");
    expect(primary).toHaveLength(1);
    const asset = ownerBasisSentences({ kind: "asset", assets: 2, affected: 4, team }, t, team);
    expect(asset[0]).toContain("The team Payments team is set as the owner of 2 of the");
    expect(asset).toHaveLength(1);
  });

  it("keeps the person sentences without a team", () => {
    expect(ownerBasisSentences(group, t)).toHaveLength(1);
    expect(ownerBasisSentences(group, t)[0]).toMatch(/^Owner of the asset group Payments servers/);
  });
});
