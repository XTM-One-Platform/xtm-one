// SPDX-License-Identifier: Apache-2.0

// #5394: the Tickets behaviors table never shows the provider's raw account id as the default assignee.
import { describe, expect, it } from "vitest";

import { assigneeOf, assigneeText } from "./ticket-behavior-assignee";

const JIRA_ID = "712020:88dc0129-c403-4e25-9913-2cce069d7d1e";
const t = (key: string) => `t:${key}`;

describe("default assignee of a ticket behaviour (#5394)", () => {
  it("names a Jira accountId the integration resolved", () => {
    const b = { sync: { assignee: JIRA_ID }, assignee_name: "Ada Lovelace" };
    expect(assigneeOf(b)).toEqual({ kind: "named", name: "Ada Lovelace" });
    expect(assigneeText(b, t)).toBe("Ada Lovelace");
  });

  it("says an unresolved id is an unknown user and keeps the id for the tooltip only", () => {
    const b = { sync: { assignee: JIRA_ID }, assignee_name: null };
    expect(assigneeOf(b)).toEqual({ kind: "unknown", id: JIRA_ID });
    expect(assigneeText(b, t)).toBe("t:Unknown user");
    expect(assigneeText({ sync: { assignee: JIRA_ID } }, t)).not.toContain(JIRA_ID);
  });

  it("says Unassigned when no assignee is set", () => {
    expect(assigneeOf({ sync: {}, assignee_name: null })).toEqual({ kind: "none" });
    expect(assigneeText({ sync: { assignee: "  " } }, t)).toBe("t:Unassigned");
  });

  it("gives the CSV export, the sort and the search the name, never the id", () => {
    const rows = [
      { sync: { assignee: JIRA_ID }, assignee_name: "Ada Lovelace" },
      { sync: { assignee: "octocat" }, assignee_name: "octocat" },
    ];
    expect(rows.map((b) => assigneeText(b, t))).toEqual(["Ada Lovelace", "octocat"]);
  });
});
