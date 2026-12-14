// SPDX-License-Identifier: Apache-2.0

/** The owner picker of the case actions searches people and teams (#5246); its pure parts. */
import { describe, expect, it } from "vitest";
import type { Group } from "@/types";
import { matchingTeams, ownerFields } from "./CasesBulkActions";

const group = (id: string, name: string): Group => ({ id, name, member_count: 3 }) as unknown as Group;

describe("the case owner choice (#5246)", () => {
  it("sends a team as owner_group_id and a person as owner_user_id, never both", () => {
    expect(ownerFields({ kind: "team", team: group("g-1", "CTEM Operators") })).toEqual({ owner_group_id: "g-1" });
    expect(ownerFields({ kind: "person", person: { id: "u-1", full_name: "Ada", email: "ada@example.com" } })).toEqual({ owner_user_id: "u-1" });
  });

  it("matches teams by name from two letters, sorted by name", () => {
    const groups = [group("g-2", "Payments ops"), group("g-1", "CTEM Operators"), group("g-3", "Finance")];
    expect(matchingTeams(groups, "o")).toEqual([]);
    expect(matchingTeams(groups, " op ").map((g) => g.id)).toEqual(["g-1", "g-2"]);
    expect(matchingTeams(groups, "ctem").map((g) => g.name)).toEqual(["CTEM Operators"]);
  });
});
