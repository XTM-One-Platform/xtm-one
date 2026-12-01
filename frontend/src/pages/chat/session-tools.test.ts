import { describe, expect, it } from "vitest";
import { lentIntegrations } from "./session-tools";

const label = (provider: string, owner: string | null) => `${owner}'s ${provider}, through this agent`;

describe("lentIntegrations", () => {
  it("names each row the server says the agent lends, by provider and owner", () => {
    const rows = lentIntegrations(
      [
        { id: "gh-1", provider: "github" },
        { id: "jira-1", provider: "jira" },
      ],
      "Alice",
      label,
    );
    expect(rows.map((r) => [r.id, r.provider, r.name])).toEqual([
      ["gh-1", "github", "Alice's github, through this agent"],
      ["jira-1", "jira", "Alice's jira, through this agent"],
    ]);
  });

  it("lists nothing when the server lends nothing", () => {
    expect(lentIntegrations(null, "Alice", label)).toEqual([]);
    expect(lentIntegrations(undefined, null, label)).toEqual([]);
  });
});
