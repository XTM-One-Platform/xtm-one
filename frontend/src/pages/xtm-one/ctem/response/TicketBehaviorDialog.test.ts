// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import type { TicketBehavior } from "@/hooks/api/useTicketBehaviorsApi";
import { DEFAULT_TICKETING_SYNC } from "@/lib/organization-profile";

import { draftProblem, fieldsOf } from "./TicketBehaviorDialog";

const STORED: TicketBehavior = {
  id: "b1",
  key: "cloud",
  is_default: false,
  name: "Cloud",
  owner_group_id: "g1",
  owner_group_name: "Cloud",
  integration: "jira-1",
  project: "CLOUD",
  repository_mode: "fixed",
  repository: "",
  sync: { record_type: "Bug" },
  configured: true,
  revision: 3,
  updated_at: null,
};

describe("ticket behaviour dialog (#5258)", () => {
  it("opens a stored behaviour with its fields and the sync filled with the defaults", () => {
    const fields = fieldsOf(STORED);
    expect(fields.owner_group_id).toBe("g1");
    expect(fields.project).toBe("CLOUD");
    expect(fields.sync).toEqual({ ...DEFAULT_TICKETING_SYNC, record_type: "Bug" });
    expect(fieldsOf(null)).toMatchObject({ owner_group_id: null, integration: "", project: "", repository_mode: "fixed" });
  });

  it("lets an empty Default save (no ticket), never an empty team behaviour", () => {
    const empty = fieldsOf(null);
    expect(draftProblem(empty, true, "")).toBeNull();
    expect(draftProblem(empty, false, "")).toBe("Pick the team this behaviour is for.");
    expect(draftProblem({ ...empty, owner_group_id: "g1" }, false, "")).toBe("Pick the integration the tickets are opened in.");
  });

  it("asks for the project of a Jira or ServiceNow behaviour and the repository of a fixed GitHub one", () => {
    const jira = { ...fieldsOf(STORED), project: "" };
    expect(draftProblem(jira, false, "jira")).toBe("Pick the project the tickets are opened in.");
    expect(draftProblem(fieldsOf(STORED), false, "jira")).toBeNull();
    const github = { ...fieldsOf(STORED), project: "", repository_mode: "fixed" as const, repository: "" };
    expect(draftProblem(github, false, "github")).toBe("Name the repository the issues are opened in.");
    expect(draftProblem({ ...github, repository_mode: "finding" }, false, "github")).toBeNull();
  });
});
