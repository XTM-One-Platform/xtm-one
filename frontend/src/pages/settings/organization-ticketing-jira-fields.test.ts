// SPDX-License-Identifier: Apache-2.0

// #4899: the CTEM case sync card edits the Jira field map and the default assignee. The save refusal
// of either is parsed to the control it names; the form keeps both through a save, cleaned; the
// Jira-only controls stay on the Forms standard (an info bubble on every field, aria-invalid on a
// refused one) and never show for ServiceNow.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { sameTicketingTarget } from "@/hooks/api/useOrganizationContextApi";
import { DEFAULT_TICKETING_SYNC, ticketingSyncOf } from "@/lib/organization-profile";

import { ticketingRefusalOf, ticketingSyncRefusalOf, ticketingSyncRefusalText, ticketingSyncUnreadCause } from "./organization-ticketing-refusal";

const SOURCE = readFileSync(resolve(__dirname, "OrganizationTicketingJiraFields.tsx"), "utf8");
const CARD = readFileSync(resolve(__dirname, "OrganizationTicketingSync.tsx"), "utf8");
const HOOKS = readFileSync(resolve(__dirname, "../../hooks/api/useOrganizationContextApi.ts"), "utf8");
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

describe("ticketing sync options read cause (UX r1 B2 of #4918)", () => {
  it("names an unauthorized integration and links to Integrations", () => {
    expect(ticketingSyncUnreadCause({ reason_code: "not_authorized" }, false, echo)).toEqual({
      text: "The Jira integration is not authorized: authorize it in Integrations.",
      integrations: true,
    });
  });

  it("says nothing when everything was read, and the read failure otherwise", () => {
    expect(ticketingSyncUnreadCause({ reason_code: null }, false, echo)).toBeNull();
    expect(ticketingSyncUnreadCause(undefined, true, echo)?.text).toContain("then retry");
    expect(ticketingSyncUnreadCause({ reason_code: "integration_missing" }, false, echo)?.integrations).toBe(false);
  });
});

describe("ticketing sync options key inputs (UX r4 B1 of #4918)", () => {
  // [...prefix, integration, project, record_type, assignee, user search]
  const key = (over: Partial<Record<"integration" | "project" | "record_type" | "assignee" | "q", string>> = {}) => {
    const k = { integration: "jira-1", project: "SEC", record_type: "Bug", assignee: "", q: "", ...over };
    return ["organization-context", "ticketing-sync-options", k.integration, k.project, k.record_type, k.assignee, k.q];
  };

  it("keeps the previous answer when only the assignee changes", () => {
    expect(sameTicketingTarget(key(), key({ assignee: "acc-2" }))).toBe(true);
  });

  it("keeps the previous answer when only the user search changes", () => {
    expect(sameTicketingTarget(key(), key({ q: "ann" }))).toBe(true);
  });

  it("drops the previous answer when the project changes", () => {
    expect(sameTicketingTarget(key(), key({ project: "OPS" }))).toBe(false);
  });

  it("drops the previous answer when the record type changes", () => {
    expect(sameTicketingTarget(key(), key({ record_type: "Task" }))).toBe(false);
  });

  it("drops the previous answer when the integration changes", () => {
    expect(sameTicketingTarget(key(), key({ integration: "jira-2" }))).toBe(false);
  });

  it("never matches a key of another shape", () => {
    expect(sameTicketingTarget(key().slice(0, 5), key())).toBe(false);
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

  it("never shows a raw Jira field or account id where a person reads (UX r1 B1 of #4918)", () => {
    expect(SOURCE).not.toMatch(/\?\? fieldId\b/);
    expect(SOURCE).not.toMatch(/\|\| sync\.assignee\b/);
    expect(SOURCE).not.toMatch(/label: fieldId\b/);
    expect(SOURCE).not.toMatch(/description: value \}/);
    expect(SOURCE).toContain('t_i18n("Jira user, name not read")');
    expect(SOURCE).toContain('t_i18n("Remove {name}", { name: fieldName(fieldId) })');
  });

  it("draws the clear button of a field value inside its trigger, as the assignee picker (UX r1 B3 of #4918)", () => {
    expect(SOURCE).not.toContain('searchable="auto"');
  });

  it("gives the disabled Map a field button its reason on a focusable wrapper (UX r1 B2 of #4918)", () => {
    expect(SOURCE).toMatch(/<Tip content=\{mapBlocked\} wrap="auto">/);
    expect(SOURCE).toMatch(/onClick=\{\(\) => void options\.refetch\(\)\}/);
  });

  it("searches the assignable users on the server", () => {
    expect(SOURCE).toMatch(/onSearchChange=\{setUserQuery\}/);
  });

  it("debounces the user search and keeps the options on screen while it runs (review of #4918)", () => {
    expect(SOURCE).toMatch(/useDebounce\(userQuery\.trim\(\), USER_SEARCH_DEBOUNCE_MS\)/);
    expect(SOURCE).not.toMatch(/assignee: sync\.assignee \}, userQuery,/);
    expect(HOOKS).toMatch(/placeholderData: \(previous, previousQuery\) =>/);
  });

  it("shows a reading state, never the not-read state, while a target's read is pending (UX r3 B1 of #4918)", () => {
    expect(SOURCE).toMatch(/useDebounce\(target\.project, TARGET_DEBOUNCE_MS\)/);
    // A reader never reads the options (#5131): the reading state is an administrator's alone.
    expect(SOURCE).toMatch(
      /const reading = isAdmin && \(settledProject !== target\.project \|\| settledRecordType !== sync\.record_type \|\| options\.isPending\);/,
    );
    expect(SOURCE).toMatch(/const fields = reading \? null :/);
    expect(SOURCE).toMatch(/const cause = reading \? null :/);
    expect(SOURCE).toMatch(/reading\s*\?\s*t_i18n\("Reading the project's fields…"\)/);
    // The value pickers keep their shape while reading: never the plain input of a free field.
    expect(SOURCE).toMatch(/\) : reading \? \(/);
  });

  it("debounces the record type like the project and names the remove button by row while reading (UX r4 B2, B3 of #4918)", () => {
    expect(SOURCE).toMatch(/useDebounce\(sync\.record_type, TARGET_DEBOUNCE_MS\)/);
    expect(SOURCE).toMatch(/record_type: settledRecordType,/);
    expect(SOURCE).toMatch(/settledRecordType !== sync\.record_type/);
    expect(SOURCE).toMatch(/reading \? t_i18n\("Remove mapped field \{row\}", \{ row: count\(rowIndex \+ 1\) \}\)/);
  });

  it("labels the assignee from the user list, never a placeholder's name, and waits with the other pickers (UX r4 B1, A2 of #4918)", () => {
    expect(SOURCE).toMatch(/users\.find\(\(user\) => user\.account_id === sync\.assignee\)\?\.name/);
    expect(SOURCE).toMatch(/!options\.isPlaceholderData && options\.data\?\.assignee_name/);
    expect(SOURCE).toMatch(/disabled=\{reading\}\s*clearable\s*placeholder=\{t_i18n\("Unassigned"\)\}/);
  });

  it("pairs the default assignee with the card's last half tile and draws the wide tiles after it (#5036)", () => {
    const read = SOURCE.slice(SOURCE.indexOf("if (!editing) {"), SOURCE.indexOf("const cause ="));
    const assignee = read.indexOf('t_i18n("Default assignee")');
    expect(assignee).toBeGreaterThan(-1);
    expect(read.indexOf("{wideTiles}")).toBeGreaterThan(assignee);
    expect(read.indexOf('t_i18n("Project fields by severity")')).toBeGreaterThan(read.indexOf("{wideTiles}"));
    // Edit view: the assignee is alone in its grid, so it spans the row.
    expect(SOURCE).toMatch(/<SettingsField\s+wide\s+id=\{`\$\{idPrefix\}-assignee`\}/);
  });

  it("shows the Jira controls for a Jira target only", () => {
    expect(CARD).toMatch(/const jiraTarget = provider === "jira" && Boolean\(target\?\.integration && target\.project\);/);
  });
});
