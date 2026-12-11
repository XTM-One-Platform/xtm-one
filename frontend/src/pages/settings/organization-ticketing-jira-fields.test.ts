// SPDX-License-Identifier: Apache-2.0

// #4899: the CTEM case sync card edits the Jira field map and the default assignee. The save refusal
// of either is parsed to the control it names; the form keeps both through a save, cleaned; the
// Jira-only controls stay on the Forms standard (an info bubble on every field, aria-invalid on a
// refused one) and never show for ServiceNow.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { DEFAULT_TICKETING_SYNC, ticketingSyncOf } from "@/lib/organization-profile";

import { ticketingRefusalOf, ticketingSyncRefusalOf, ticketingSyncRefusalText } from "./organization-ticketing-refusal";

const SOURCE = readFileSync(resolve(__dirname, "OrganizationTicketingJiraFields.tsx"), "utf8");
const CARD = readFileSync(resolve(__dirname, "OrganizationTicketingSync.tsx"), "utf8");
const echo = (text: string) => text;

describe("ticketing sync refusals (#4899)", () => {
  it("names the refused field and severity of a field_map value", () => {
    const refusal = ticketingSyncRefusalOf({ detail: { field: "ticketing.sync.field_map.customfield_10049.P1", code: "fix_ticketing_field" } });
    expect(refusal).toEqual({ code: "fix_ticketing_field", setting: "field_map", fieldId: "customfield_10049", severity: "P1" });
    expect(ticketingSyncRefusalText(refusal!, echo)).toContain("does not offer this value");
  });

  it("names a refused field without a severity", () => {
    const refusal = ticketingSyncRefusalOf({ detail: { field: "ticketing.sync.field_map.customfield_1", code: "x" } });
    expect(refusal).toMatchObject({ setting: "field_map", fieldId: "customfield_1", severity: "" });
    expect(ticketingSyncRefusalText(refusal!, echo)).toContain("has no such field");
  });

  it("names a refused assignee", () => {
    const refusal = ticketingSyncRefusalOf({ detail: { field: "ticketing.sync.assignee", code: "x" } });
    expect(refusal).toMatchObject({ setting: "assignee" });
    expect(ticketingSyncRefusalText(refusal!, echo)).toContain("cannot be assigned");
  });

  it("leaves the project refusal and any other error to their own handlers", () => {
    const project = { detail: { field: "ticketing.project", code: "fix_ticketing_project", project: "SEC" } };
    expect(ticketingSyncRefusalOf(project)).toBeNull();
    expect(ticketingRefusalOf(project)).not.toBeNull();
    expect(ticketingSyncRefusalOf(new Error("boom"))).toBeNull();
    expect(ticketingSyncRefusalOf({ detail: "text" })).toBeNull();
  });
});

describe("ticketing sync form values (#4899)", () => {
  it("fills field_map and assignee on an older stored sync", () => {
    expect(ticketingSyncOf({ on_reopen: "linked" })).toEqual({ ...DEFAULT_TICKETING_SYNC, on_reopen: "linked", field_map: {}, assignee: "" });
  });

  it("copies the field map so an edit never mutates the stored profile", () => {
    const stored = { field_map: { customfield_1: { P1: "High" } } };
    const sync = ticketingSyncOf(stored);
    sync.field_map.customfield_1.P1 = "Low";
    expect(stored.field_map.customfield_1.P1).toBe("High");
  });
});

describe("OrganizationTicketingJiraFields form standard (#4899)", () => {
  it("gives every field an info bubble in edit and read mode", () => {
    const fields = SOURCE.match(/<SettingsField\b[\s\S]*?>/g) ?? [];
    expect(fields.length).toBe(3);
    for (const field of fields) expect(field).toMatch(/info=\{t_i18n\(JIRA_FIELD_INFO\./);
    const tiles = SOURCE.match(/<SettingsReadField\b[\s\S]*?\/>/g) ?? [];
    expect(tiles.length).toBe(2);
    for (const tile of tiles) expect(tile).toMatch(/info=\{t_i18n\(JIRA_FIELD_INFO\./);
  });

  it("marks a refused control with aria-invalid and its error line, never a toast", () => {
    expect(SOURCE).toMatch(/aria-invalid=\{fieldRefused \|\| undefined\}/);
    expect(SOURCE).toMatch(/aria-invalid=\{valueRefused \|\| undefined\}/);
    expect(SOURCE).toMatch(/aria-invalid=\{assigneeRefused \|\| undefined\}/);
    expect(SOURCE).not.toContain("toast(");
  });

  it("searches the assignable users on the server", () => {
    expect(SOURCE).toMatch(/onSearchChange=\{setUserQuery\}/);
  });

  it("shows the Jira controls for a Jira target only", () => {
    expect(CARD).toMatch(/const jira = provider === "jira" && Boolean\(target\?\.integration && target\.project\);/);
  });
});
