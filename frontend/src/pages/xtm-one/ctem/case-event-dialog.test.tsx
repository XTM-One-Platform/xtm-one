// The History event dialog says each thing once (UX round 1 on #1708, B1): a gate row
// leaves "What happened" and the record's own title to the dialog title, a note row is
// titled "Added a note" and shows its text once, under Note; a single fact spans the
// body instead of half a two-column grid (B2).

import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseEvent, CtemCaseGateRecord } from "@/hooks/api/useCtemCasesApi";
import type { AuditRow } from "@/lib/ctem-case-audit";
import { CaseEventDialog } from "./CaseEventDialog";
import { splitNoteReferences } from "./note-references";

const LOOP_REFERENCES =
  "Escalated.\n\nReferences: Loop Orchestrator run f257be7d-18da-4683-8692-fcc90866c166; Remediation Coordinator run ab2b54d3-38de-4818-905c-b7a92784b45b; decision 8a0f340e; case bce3ec3a, decision c53130c8.";

function ev(over: Partial<CtemCaseEvent>): CtemCaseEvent {
  return { at: "2026-11-23T12:41:00Z", actor: "system", kind: "note", issue: null, from: null, to: null, reason: null, evidence: null, ...over };
}

function row(event: CtemCaseEvent): AuditRow {
  return { kind: "event", key: "k1", at: event.at, phase: "validation", autonomy: "system", actorType: "system", event };
}

const GATE: CtemCaseGateRecord = {
  key: "ctem.validation.non_readonly",
  phase: "validation",
  status: "answered",
  asked_at: "2026-11-23T11:56:00Z",
  asked_of: null,
  asked_by_agent: null,
  deadline: null,
  answered_at: "2026-11-23T12:41:00Z",
  answered_by: { id: "u-1", name: "Samuel Hassine" },
  surface: null,
  option: { key: "A", label: "Launch the atomic test" },
  comment: null,
  reason: null,
  passed_at: null,
  wait_seconds: null,
  decision_id: null,
  work_item_id: null,
  recorded_on_case: true,
  next: null,
};

function open(r: AuditRow, action: string, gates?: CtemCaseGateRecord[]) {
  renderWithProviders(
    <MemoryRouter>
      <CaseEventDialog
        row={r}
        onClose={vi.fn()}
        renderEvent={(e) => <span>{`rendered ${e.kind}`}</span>}
        renderRun={() => null}
        actorName={() => "System"}
        actionText={() => action}
        changeText={() => null}
        personName={() => null}
        gates={gates}
        backTo="/cases/c1"
      />
    </MemoryRouter>,
  );
  return screen.getByTestId("ctem-case-event-dialog");
}

describe("CaseEventDialog", () => {
  it("leaves a gate row's story to its decision record, titled once by the dialog", () => {
    const dialog = open(row(ev({ kind: "gate", from: GATE.key, to: "approved" })), "Validation of a test that changes the target", [GATE]);
    expect(within(dialog).queryByTestId("ctem-case-event-what")).toBeNull();
    expect(within(dialog).getAllByText("Validation of a test that changes the target")).toHaveLength(1);
    expect(within(dialog).getByTestId("ctem-case-event-gate-record")).toBeInTheDocument();
  });

  it("titles a note row 'Added a note' and shows its text once, under Note", () => {
    const text = "Patch window agreed with the network team for Thursday.";
    const dialog = open(row(ev({ kind: "note", reason: text, headline: text })), text);
    expect(within(dialog).getByRole("heading", { name: "Added a note" })).toBeInTheDocument();
    expect(within(dialog).getAllByText(text)).toHaveLength(1);
    expect(within(dialog).getByTestId("ctem-case-event-note").textContent).toBe(text);
    expect(within(dialog).queryByTestId("ctem-case-event-what")).toBeNull();
  });

  it("draws a set-apart note from its content, a device name never read as markdown (#7056)", () => {
    const reason = "set apart #4331: no affected product read on these members";
    const dialog = open(row(ev({ kind: "note", to: "lab_*a*_1, lab-silent", reason, headline: reason })), "Set apart");
    expect(within(dialog).getByTestId("ctem-case-event-note").textContent).toBe(
      "Set apart because the inventory lists no affected product on these devices: lab_*a*_1, lab-silent",
    );
    expect(dialog.textContent).not.toContain("#4331");
  });

  it("leaves the reference of a person's validation to What happened, said once (UX round 1 on #7374, B1)", () => {
    const dialog = open(row(ev({ kind: "validation", to: "passed", evidence: "manual:Report 12" })), "Recorded a validation");
    expect(within(dialog).getByTestId("ctem-case-event-what")).toBeInTheDocument();
    expect(within(dialog).queryByTestId("ctem-case-event-evidence")).toBeNull();
  });

  it("never calls the product of a recorded fixed version evidence (UX round 2 on #7374, B9)", () => {
    const dialog = open(row(ev({ kind: "fixed_version", to: "1.27.4", reason: "Vendor advisory 2026-12", evidence: "nginx" })), "Recorded the fixed version");
    expect(within(dialog).getByTestId("ctem-case-event-what")).toBeInTheDocument();
    expect(within(dialog).queryByTestId("ctem-case-event-evidence")).toBeNull();
  });

  it("says once what a close set aside, in its title (#7548)", () => {
    const dialog = open(row(ev({ kind: "signals_set_aside", from: "opencrq/no_source", to: "3" })), "Set aside the waiting signals of the same cause: 3 signals");
    expect(within(dialog).getAllByText(/Set aside the waiting signals/)).toHaveLength(1);
    expect(within(dialog).queryByTestId("ctem-case-event-what")).toBeNull();
    expect(dialog.textContent).not.toContain("opencrq/no_source");
  });

  it("renders a note as markdown and never runs its HTML (#4361)", () => {
    const dialog = open(row(ev({ kind: "note", reason: "**Done**\n- a\n- b\n\n<script>alert(1)</script>" })), "Added a note");
    const note = within(dialog).getByTestId("ctem-case-event-note");
    expect(note.querySelector("strong")?.textContent).toBe("Done");
    expect(note.querySelectorAll("li")).toHaveLength(2);
    expect(note.querySelector("script")).toBeNull();
  });

  it("shows typed HTML as text, never runs or drops it (UX round 1 on #4375, B3)", () => {
    const dialog = open(row(ev({ kind: "note", reason: "Upgrade to <fixed version> now.\n\n<script>alert(1)</script>" })), "Added a note");
    const note = within(dialog).getByTestId("ctem-case-event-note");
    expect(note.textContent).toContain("<fixed version>");
    expect(note.textContent).toContain("<script>alert(1)</script>");
    expect(note.querySelector("script")).toBeNull();
  });

  it("draws the References line by name, no id in visible text (UX round 1 on #4375, B2)", () => {
    const runId = "1b2c3d4e-0000-4a4a-8b8b-1234567890ab";
    const reason = `Read with [1] in run [2].\n\nReferences: [1] find_assets_running; [2] run ${runId}; [3] gate ctem.remediation.decision; [4] work item ctem:remediation:8697dab6`;
    const dialog = open(row(ev({ kind: "note", reason })), "Added a note");
    const refs = within(dialog).getByTestId("ctem-case-event-references");
    expect(within(dialog).getByTestId("ctem-case-event-note").textContent).not.toContain("References:");
    expect(dialog.textContent).not.toMatch(/[0-9a-f]{8}-[0-9a-f]{4}-/);
    expect(dialog.textContent).not.toContain("ctem.remediation.decision");
    expect(dialog.textContent).not.toContain("ctem:remediation:8697dab6");
    expect(refs.textContent).toContain("Decide: choose the remediation option");
    expect(within(refs).getByRole("link", { name: "Run" }).getAttribute("href")).toBe(`/operations/executions/${runId}`);
    expect(refs.querySelectorAll("li")).toHaveLength(4);
  });

  it("reads a legacy 'via <tool>' entry as the tool by name (UX round 2 on #4375, B4)", () => {
    const reason = "Checked again via [5].\n\nReferences: [5] via find_assets_running";
    const dialog = open(row(ev({ kind: "note", reason })), "Added a note");
    const refs = within(dialog).getByTestId("ctem-case-event-references");
    expect(refs.textContent).toContain("Find assets running");
    expect(refs.textContent).not.toMatch(/Reference(?!s)/);
  });

  it("reads every entry of a Loop References line, agent names and compound entries included (#4437)", () => {
    const { prose, references } = splitNoteReferences(LOOP_REFERENCES);
    expect(prose).toBe("Escalated.");
    expect(references.map((r) => [r.kind, r.id, r.by])).toEqual([
      ["run", "f257be7d-18da-4683-8692-fcc90866c166", "Loop Orchestrator"],
      ["run", "ab2b54d3-38de-4818-905c-b7a92784b45b", "Remediation Coordinator"],
      ["decision", "8a0f340e", null],
      ["case", "bce3ec3a", null],
      ["decision", "c53130c8", null],
    ]);
  });

  it("never draws a reference as a bare 'Reference' label (#4437)", () => {
    const dialog = open(row(ev({ kind: "note", reason: LOOP_REFERENCES })), "Added a note");
    const rows = Array.from(within(dialog).getByTestId("ctem-case-event-references").querySelectorAll("li"));
    expect(rows).toHaveLength(5);
    for (const li of rows) expect(li.textContent?.trim()).not.toBe("Reference");
    expect(rows[0].textContent).toContain("Loop Orchestrator");
    expect(within(rows[0]).getByRole("link", { name: "Run" }).getAttribute("href")).toBe("/operations/executions/f257be7d-18da-4683-8692-fcc90866c166");
    expect(rows[1].textContent).toContain("Remediation Coordinator");
    expect(rows[2].textContent).toContain("8a0f340e");
    expect(rows[3].textContent).toContain("bce3ec3a");
    expect(rows[4].textContent).toContain("c53130c8");
  });

  it("keeps the text of an entry it cannot classify (#4437)", () => {
    const dialog = open(row(ev({ kind: "note", reason: "Done.\n\nReferences: [1] the vendor advisory of March." })), "Added a note");
    const refs = within(dialog).getByTestId("ctem-case-event-references");
    expect(refs.textContent).toContain("the vendor advisory of March");
    expect(refs.textContent).not.toMatch(/Reference(?!s)/);
  });

  it("never prints an applied change's evidence JSON (UX round 1 on #2076, B2)", () => {
    const evidence = JSON.stringify({ ids: ["ioc-1"], rollback: "Delete the indicator" });
    const dialog = open(row(ev({ kind: "applied_change", from: "Microsoft Defender", to: "ioc_prevention", evidence })), "Applied a change");
    expect(within(dialog).queryByTestId("ctem-case-event-evidence")).toBeNull();
    expect(dialog.textContent).not.toContain("ioc-1");
  });

  it("never prints the record a source's note keeps, its text alone (UX round 2 on #6881, B2)", () => {
    const reason = "AttackIQ: Endpoint baseline was stopped on db-02.lab.example";
    const evidence = JSON.stringify({ run: "f43bc563-0000-4a4a-8b8b-1234567890ab", simulation: "Endpoint baseline" });
    const dialog = open(row(ev({ kind: "note", reason, evidence })), reason);
    expect(within(dialog).getByTestId("ctem-case-event-note").textContent).toBe(reason);
    expect(within(dialog).queryByTestId("ctem-case-event-evidence")).toBeNull();
    expect(dialog.textContent).not.toContain("f43bc563");
  });

  it("keeps the evidence a person or an agent wrote in words on a note", () => {
    const dialog = open(row(ev({ kind: "note", reason: "Checked.", evidence: "Change CHG-1042" })), "Added a note");
    expect(within(dialog).getByTestId("ctem-case-event-evidence").textContent).toContain("Change CHG-1042");
  });

  it("keeps What happened for any other row", () => {
    const dialog = open(row(ev({ kind: "retargeted" })), "Changed the target version");
    expect(within(dialog).getByTestId("ctem-case-event-what").textContent).toContain("rendered retargeted");
  });
});
