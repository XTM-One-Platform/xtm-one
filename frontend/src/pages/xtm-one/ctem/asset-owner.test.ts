// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { EffectiveOwner } from "@/hooks/api/useAssetOwnersApi";
import { NO_OWNER, assetPickerOwners, fallbackLabel, ownerChoice, ownerDetail, ownerName, ownerOrigin, ownerValue } from "./AssetOwner";
import { bulkScope, suggestionSourceLabel, unresolvedQuery, unresolvedSubjectPath } from "./UnresolvedOwnersCard";

// The catalog lookup stands in for t_i18n: the key with its values filled.
const t = ((key: string, values?: Record<string, unknown>) =>
  Object.entries(values ?? {}).reduce((out, [k, v]) => out.replace(`{${k}}`, String(v)), key)) as unknown as Parameters<typeof ownerName>[1];

const team = { kind: "group" as const, id: "g1", name: "Payments team", members: 4 };
const person = { kind: "user" as const, id: "u1", name: "Ada Lovelace", email: "ada@example.com" };

describe("asset owner (#5152)", () => {
  it("names a team and a person, and a deleted one without its id", () => {
    expect(ownerName(team, t)).toBe("Payments team");
    expect(ownerName(person, t)).toBe("Ada Lovelace");
    expect(ownerName({ kind: "group", id: "g9" }, t)).toBe("Deleted team");
    expect(ownerName({ kind: "user", id: "u9" }, t)).toBe("Deleted account");
    expect(ownerName(null, t)).toBe("");
  });

  it("gives a person's email and a team's size as the second line", () => {
    expect(ownerDetail(person, t)).toBe("ada@example.com");
    expect(ownerDetail(team, t)).toContain("Team");
    expect(ownerDetail({ kind: "user", id: "u9" }, t)).toBe("");
  });

  it("says where the owner comes from", () => {
    const base: EffectiveOwner = { owner: team, origin: "asset", via_group: null, contributors: [] };
    expect(ownerOrigin(base, t)).toBe("Set on the asset");
    expect(ownerOrigin({ ...base, origin: "asset_group", via_group: { id: "x", name: "Endpoints" } }, t)).toBe("Inherited from Endpoints");
    expect(ownerOrigin({ ...base, origin: "default" }, t)).toBe("Default case owner");
    expect(ownerOrigin({ ...base, owner: null, origin: null }, t)).toBe("");
  });

  it("names what removing the asset's owner leaves, never a bare No owner while one remains (UX r1 B2)", () => {
    const inherited: EffectiveOwner = { owner: team, origin: "asset_group", via_group: { id: "x", name: "Endpoints" }, contributors: [] };
    expect(fallbackLabel(inherited, t)).toBe("Use the inherited owner (Payments team, from Endpoints)");
    expect(fallbackLabel({ ...inherited, owner: person, origin: "default", via_group: null }, t)).toBe("Use the default case owner (Ada Lovelace)");
    expect(fallbackLabel(null, t)).toBe("No owner");
    expect(fallbackLabel({ owner: null, origin: null, via_group: null, contributors: [] }, t)).toBe("No owner");
  });

  it("opens an asset's picker on what it resolves to, on its page and in a Suggested owners row (UX r2 B1)", () => {
    const inherited: EffectiveOwner = { owner: team, origin: "asset_group", via_group: { id: "x", name: "Endpoints" }, contributors: [] };
    const byDefault: EffectiveOwner = { owner: person, origin: "default", via_group: null, contributors: [] };
    const own: EffectiveOwner = { owner: person, origin: "asset", via_group: null, contributors: [], fallback: inherited };
    expect(assetPickerOwners(inherited)).toEqual({ current: null, fallback: inherited });
    expect(fallbackLabel(assetPickerOwners(byDefault).fallback, t)).toBe("Use the default case owner (Ada Lovelace)");
    expect(assetPickerOwners(own)).toEqual({ current: person, fallback: inherited });
    expect(assetPickerOwners({ owner: null, origin: null, via_group: null, contributors: [] })).toEqual({ current: null, fallback: null });
    expect(fallbackLabel(assetPickerOwners(undefined).fallback, t)).toBe("No owner");
  });

  it("links an unresolved suggestion to its asset or group", () => {
    expect(unresolvedSubjectPath({ subject_kind: "asset", subject_id: "a1" })).toBe("/ctem/inventory/assets/a1");
    expect(unresolvedSubjectPath({ subject_kind: "asset_group", subject_id: "g1" })).toBe("/ctem/inventory/asset-groups/g1");
  });

  it("names every suggestion source, the former owner field included (#5393)", () => {
    expect(suggestionSourceLabel(t, "text owner")).toBe("Former owner field");
    expect(suggestionSourceLabel(t, "opencrq")).toBe("OpenCRQ");
  });

  it("asks the server for the table's page, search, sort and filters (#5393)", () => {
    const query = unresolvedQuery({
      search: "squad",
      sort: { key: "subject", direction: "desc" },
      page: 2,
      pageSize: 25,
      filters: { source: ["openaev"], kind: ["asset_group", "bogus"] },
    });
    expect(query).toEqual({ offset: 50, limit: 25, q: "squad", sort: "subject", direction: "desc", sources: ["openaev"], kinds: ["asset_group"] });
    expect(unresolvedQuery({ search: "", sort: { key: "nope", direction: "asc" }, page: 0, pageSize: 25, filters: {} }).sort).toBe("text");
    expect(unresolvedQuery({ search: "", sort: null, page: 0, pageSize: 25, filters: {} }, true).dismissed).toBe(true);
  });

  it("sends a bulk action on the selected rows, or on every match of the filters (#5393 UX r1 B1)", () => {
    const query = { q: "squad", sources: ["openaev"], kinds: ["asset"] };
    expect(bulkScope(query, ["asset:host:a:1", "asset_group:g1"], false)).toEqual({
      subjects: [
        { subject_kind: "asset", subject_key: "host:a:1" },
        { subject_kind: "asset_group", subject_key: "g1" },
      ],
    });
    expect(bulkScope(query, ["asset:x"], true)).toEqual({ q: "squad", source: ["openaev"], kind: ["asset"] });
  });

  it("round-trips a picker value to the write it makes", () => {
    expect(ownerValue(team)).toBe("group:g1");
    expect(ownerValue(person)).toBe("user:u1");
    expect(ownerValue(null)).toBe(NO_OWNER);
    expect(ownerChoice("group:g1")).toEqual({ group_id: "g1" });
    expect(ownerChoice("user:u1")).toEqual({ user_id: "u1" });
    expect(ownerChoice(NO_OWNER)).toBeNull();
  });
});
