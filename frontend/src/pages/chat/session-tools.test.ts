import { describe, expect, it } from "vitest";
import type { Agent, Integration } from "@/types";
import { lentIntegrations } from "./session-tools";

const OWNER = "owner-1";
const label = (provider: string, owner: string | null) => `${owner}'s ${provider}, through this agent`;

function agent(withheld: string[] | null = null): Pick<Agent, "user_id" | "owner_name" | "integration_bindings" | "integration_withholding"> {
  return {
    user_id: OWNER,
    owner_name: "Alice",
    integration_bindings: { github: ["gh-1"], "jira#2": ["jira-1"], slack: ["slack-mine"] },
    integration_withholding: withheld ? { integration_ids: withheld, set_by: OWNER, set_at: "2026-11-30T00:00:00Z" } : null,
  };
}

const mine = [{ id: "slack-mine", provider: "slack" } as Integration];

describe("lentIntegrations", () => {
  it("offers what the agent lends that the person cannot list", () => {
    const rows = lentIntegrations(agent(), mine, "bob", label);
    expect(rows.map((r) => [r.id, r.provider, r.name])).toEqual([
      ["gh-1", "github", "Alice's github, through this agent"],
      ["jira-1", "jira", "Alice's jira, through this agent"],
    ]);
  });

  it("leaves out what the owner withholds", () => {
    expect(lentIntegrations(agent(["gh-1"]), mine, "bob", label).map((r) => r.id)).toEqual(["jira-1"]);
  });

  it("offers the owner nothing more than their own", () => {
    expect(lentIntegrations(agent(), mine, OWNER, label)).toEqual([]);
  });
});
