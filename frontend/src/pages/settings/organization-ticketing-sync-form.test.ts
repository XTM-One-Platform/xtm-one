// SPDX-License-Identifier: Apache-2.0

// Gate: the CTEM case sync settings (OrganizationTicketingSync) stay on the
// Forms standard (Design standards s.2), as the UX round 1 of the ticketing
// sync asked: a list is a tag input, never comma-separated text, and every
// field carries its info bubble in edit and read mode.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

const SOURCE = readFileSync(resolve(__dirname, "OrganizationTicketingSync.tsx"), "utf8");
const POLICY = readFileSync(resolve(__dirname, "OrganizationTicketingPolicy.tsx"), "utf8");

describe("OrganizationTicketingSync form standard", () => {
  it("edits the labels with the shared tag input, without platform tag suggestions", () => {
    expect(SOURCE).toMatch(/<TagInput[\s\S]*?id=\{`\$\{idPrefix\}-labels`\}[\s\S]*?suggestFromPlatformTags=\{false\}/);
    expect(SOURCE).not.toMatch(/split\(","\)/);
    expect(SOURCE).not.toContain("separated by commas");
  });

  it("gives every field an info bubble in edit mode", () => {
    const fields = SOURCE.match(/<Settings(?:Switch)?Field\b[\s\S]*?>/g) ?? [];
    // create on, case reopened, record type, priority (one per severity, one in the source), labels, two switches
    expect(fields.length).toBe(7);
    for (const field of fields) expect(field).toMatch(/info=\{info\("/);
  });

  it("gives every tile an info bubble in read mode", () => {
    const tiles = SOURCE.match(/<SettingsReadField\b[\s\S]*?\/>/g) ?? [];
    // the eight settings plus the Jira resolution mapping (#4935)
    expect(tiles.length).toBe(9);
    for (const tile of tiles) expect(tile).toMatch(/info=\{info\("/);
  });

  it("offers a ServiceNow target the three tables the sync writes to, each with its meaning, never free text", () => {
    expect(SOURCE).toMatch(/serviceNow \? \(\s*<SearchableSelect[\s\S]*?id=\{`\$\{idPrefix\}-record-type`\}[\s\S]*?options=\{\[\s*\.\.\.SERVICENOW_RECORD_TYPES\.map\([\s\S]*?description: t_i18n\(SERVICENOW_RECORD_TYPE_MEANINGS\[value\]\)/);
    for (const table of ["incident", "change_request", "problem"]) expect(SOURCE).toMatch(new RegExp(`\\n  ${table}: "[A-Z]`));
  });

  it("marks a refused ServiceNow table inline on the field, from aria-invalid, not in a toast", () => {
    expect(SOURCE).toMatch(/error=\{\s*recordTypeRefused\s*\?\s*t_i18n\(/);
    expect(SOURCE).toMatch(/aria-invalid=\{recordTypeRefused \|\| undefined\}/);
  });

  it("names the refused table in the error and keeps it in the trigger as a disabled option", () => {
    expect(SOURCE).toMatch(/t_i18n\("The table \{value\} has no ticketing sync\. Pick incident, change_request or problem\.", \{ value: sync\.record_type\.trim\(\) \}\)/);
    expect(SOURCE).toMatch(/recordTypeRefused \? \[\{ value: sync\.record_type, label: sync\.record_type, disabled: true \}\]/);
  });

  it("keeps the record type select at the column width: no Clear control outside the trigger", () => {
    expect(SOURCE).not.toMatch(/\bclearable\b/);
  });

  it("explains the status mapping with an info bubble", () => {
    expect(SOURCE).toMatch(/<InfoTip content=\{[\s\S]*?info\("status_map"\)/);
  });

  it("maps a Jira resolution with its own rows and info bubble, on the Jira provider alone (#4935)", () => {
    expect(SOURCE).toMatch(/const jira = mapsTicketResolutions\(provider\)/);
    expect(SOURCE).not.toMatch(/provider !== "servicenow"/);
    expect(SOURCE).toMatch(/\{jira && \(\s*<div[^>]*data-testid="settings\.organization\.ticketing-resolution-map"/);
    expect(SOURCE).toMatch(/<InfoTip content=\{[\s\S]*?info\("resolution_map"\)/);
  });

  it("pairs the half-width read tiles first and draws the full-width ones last, no empty cell (#5036)", () => {
    const read = SOURCE.slice(SOURCE.indexOf("if (!editing) {"), SOURCE.indexOf("const setStatusRow"));
    const grid = read.slice(read.indexOf("<SettingsReadGrid"));
    const labels = [...grid.matchAll(/label=\{t_i18n\("([^"]+)"\)\}/g)].map((m) => m[1]);
    // The full-width tiles are defined apart and placed after every half tile.
    expect(labels).toEqual(["Ticket for a case", "Record type", "Labels", "Priority by severity", "Done asks for the re-test", "Case reopened", "Due date from the SLA"]);
    expect(read.indexOf('t_i18n("Status mapping")')).toBeLessThan(read.indexOf("<SettingsReadGrid"));
    // Seven half tiles without the Jira assignee: the last one spans the row.
    expect(grid).toMatch(/label=\{t_i18n\("Due date from the SLA"\)\}[\s\S]*?wide=\{!jiraTarget\}/);
    // The eligibility policy group (#4904) is a full-row group of its own, drawn after them.
    expect(grid).toMatch(/\{jiraTarget \? jiraFields\(false, wideTiles\) : wideTiles\}\s*<OrganizationTicketingPolicy [^>]*\/>\s*<\/SettingsReadGrid>/);
  });

  it("offers on_reopen off, reopening nothing (#4935)", () => {
    expect(SOURCE).toMatch(/\n {2}off: "Reopen nothing, note it on the case",/);
  });

  it("shows the ticket eligibility policy in read and edit mode, every rule with its info bubble (#4904)", () => {
    expect(SOURCE).toMatch(/<OrganizationTicketingPolicy sync=\{sync\} editing=\{false\}/);
    expect(SOURCE).toMatch(/<OrganizationTicketingPolicy sync=\{sync\} editing set=/);
    const fields = POLICY.match(/<Settings(?:Switch)?Field\b[\s\S]*?>/g) ?? [];
    expect(fields.length).toBe(4);
    for (const field of fields) expect(field).toMatch(/info=\{info\("/);
    const tiles = POLICY.match(/<SettingsReadField\b[\s\S]*?\/>/g) ?? [];
    expect(tiles.length).toBe(4);
    for (const tile of tiles) expect(tile).toMatch(/info=\{info\("/);
  });

  it("keeps the eligibility group title and its position in read mode (#5034 UX round 1, B1)", () => {
    // Read and edit mode share one heading, rendered before both branches return.
    expect(POLICY).toMatch(/const heading = \([\s\S]*?t_i18n\("Ticket eligibility"\)/);
    const readBranch = POLICY.slice(POLICY.indexOf("if (!editing)"), POLICY.indexOf("const ageId"));
    expect(readBranch).toMatch(/\{heading\}/);
    expect(readBranch).toMatch(/md:col-span-full/);
    expect(readBranch).toMatch(/<SettingsReadGrid>/);
    // Same position as edit mode: after the Jira fields and the full-width tiles, last.
    expect(SOURCE).toMatch(/\{jiraTarget \? jiraFields\(false, wideTiles\) : wideTiles\}\s*<OrganizationTicketingPolicy sync=\{sync\} editing=\{false\}[^>]*\/>\s*<\/SettingsReadGrid>/);
  });
});
