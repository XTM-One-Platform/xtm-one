// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { EffectiveOwner } from "@/hooks/api/useAssetOwnersApi";
import { NO_OWNER, ownerChoice, ownerDetail, ownerName, ownerOrigin, ownerValue } from "./AssetOwner";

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

  it("round-trips a picker value to the write it makes", () => {
    expect(ownerValue(team)).toBe("group:g1");
    expect(ownerValue(person)).toBe("user:u1");
    expect(ownerValue(null)).toBe(NO_OWNER);
    expect(ownerChoice("group:g1")).toEqual({ group_id: "g1" });
    expect(ownerChoice("user:u1")).toEqual({ user_id: "u1" });
    expect(ownerChoice(NO_OWNER)).toBeNull();
  });
});
