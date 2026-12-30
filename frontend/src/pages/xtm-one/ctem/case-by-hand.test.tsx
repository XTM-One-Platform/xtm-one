// SPDX-License-Identifier: Apache-2.0
// A person takes a case to its end from its page (#7345): what each form sends, what it says of a result that
// closes nothing, and what the page says where no fleet can run.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { CtemCaseAssetRow, CtemCaseAssetTable, CtemCaseDetail, CtemCaseFixedVersionEntry, CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseAssetsCard } from "./CaseAssetsCard";
import { useCaseByHandDialogs, validationBody, validationOutcome } from "./CaseByHandDialogs";
import { CaseFixedVersionEntry } from "./CaseFixedVersionEntry";
import { CaseOwnedBy } from "./CaseOwnedBy";
import type { ByHandAction } from "./case-actions";
import { CaseWaitsOnCell, CaseWaitsOnLine } from "./case-waits-on";

const sent = vi.hoisted(() => ({ update: vi.fn(), validate: vi.fn() }));
const lock = vi.hoisted(() => ({ reason: null as string | null }));
const rights = vi.hoisted(() => ({ decide: true, configure: false }));

vi.mock("@/hooks/useAiLockReason", () => ({ useAiLockReason: () => lock.reason }));
vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => rights }));
vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useUpdateCtemCase: () => ({ isPending: false, mutate: sent.update }),
  useRecordCtemCaseValidation: () => ({ isPending: false, mutate: sent.validate }),
}));

const KASE = { id: "c1", title: "Upgrade nginx", state: "validating", remediation_kind: "upgrade", product_label: "nginx" } as CtemCaseDetail;

function Harness({ action }: { action: ByHandAction }) {
  const { open, dialog } = useCaseByHandDialogs(KASE, KASE.id);
  return (
    <>
      <button type="button" onClick={() => open(action)}>
        open
      </button>
      {dialog}
    </>
  );
}

function openForm(action: ByHandAction) {
  renderWithProviders(<Harness action={action} />);
  fireEvent.click(screen.getByText("open"));
}

const fill = (id: string, value: string) => fireEvent.change(document.getElementById(id) as HTMLElement, { target: { value } });
const save = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

beforeEach(() => {
  sent.update.mockReset();
  sent.validate.mockReset();
  lock.reason = null;
  rights.decide = true;
});

describe("the forms of a case worked by hand", () => {
  it.each([
    ["note", "Add a note", { note: "words" }],
    ["wait", "Wait for a decision", { state: "waiting_decision", reason: "words" }],
    ["dismiss", "Dismiss as not relevant", { state: "resolved", resolution_kind: "dismissed", reason: "words" }],
  ] as const)("sends %s once it has its words", (action, button, body) => {
    openForm(action);
    expect(screen.getByRole("button", { name: button })).toBeDisabled();
    fill("case-hand-text", " words ");
    save(button);
    expect(sent.update.mock.calls[0][0]).toEqual(body);
  });

  it("records the fixed version with its product and where it was read", () => {
    openForm("fix");
    fill("case-hand-version", "1.27.4");
    expect(screen.getByRole("button", { name: "Record the fixed version" })).toBeDisabled();
    fill("case-hand-source", "vendor advisory");
    save("Record the fixed version");
    expect(sent.update.mock.calls[0][0]).toEqual({ fixed_version: "1.27.4", fixed_version_product: "nginx", fixed_version_source: "vendor advisory" });
  });

  it("puts a refused version on its own field, in words, until it is corrected (UX round 1 on #7374, B4)", () => {
    openForm("fix");
    fill("case-hand-version", "latest");
    fill("case-hand-source", "vendor advisory");
    save("Record the fixed version");
    const refuse = (detail: object) => act(() => sent.update.mock.calls[0][1].onError(Object.assign(new Error("raw server words"), { status: 422, detail })));
    refuse({ code: "invalid_version", message: "raw server words", fix: null });
    const field = document.getElementById("case-hand-version") as HTMLElement;
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a version number, for example 1.27.4.");
    expect(screen.queryByText(/raw server words/)).toBeNull();
    refuse({ code: "named_by_source", message: "raw server words", fix: "1.27.5" });
    expect(screen.getByRole("alert")).toHaveTextContent("1.27.5");
    fill("case-hand-version", "1.27.4");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("asks what was checked and says beforehand that a test closes no upgrade", () => {
    openForm("validation");
    expect(screen.getByText("The case stays open: a passing test does not show that the fix is installed.")).toBeInTheDocument();
    expect(screen.getByText("The case stays open and goes back to remediation.")).toBeInTheDocument();
    fill("case-hand-source", "CHG-1");
    save("Record a validation");
    expect(sent.validate.mock.calls[0][0]).toMatchObject({ result: "passed", evidence_type: "remediation", ref: "CHG-1" });
  });

  it("sends the evidence type of each answer", () => {
    expect(validationBody("tested", "T-1", "")).toMatchObject({ result: "passed", evidence_type: "validation" });
    expect(validationBody("exposed", "T-1", "")).toMatchObject({ result: "failed", evidence_type: "validation" });
  });

  it("says what the result did to the case", () => {
    const after = (state: string, remediation_kind = "upgrade") => ({ state, remediation_kind }) as CtemCaseDetail;
    expect(validationOutcome("installed", after("resolved"))).toBe("The case is resolved.");
    expect(validationOutcome("tested", after("validating"))).toContain("does not show that the fix is installed");
    expect(validationOutcome("exposed", after("remediating"))).toBe("The case is in remediation.");
    expect(validationOutcome("tested", after("validating", "config"))).toBe("The case stays open.");
  });
});

describe("the fixed version a person recorded", () => {
  const entry = (named: string[]): CtemCaseFixedVersionEntry => ({
    refusal: null,
    person: { version: "1.27.4", product: "nginx", source: "vendor advisory", by: "u1", at: "2026-12-30T08:00:00Z" },
    named_by_sources: named,
  });

  it("names who recorded it, where it was read, and the version a source names beside it", () => {
    renderWithProviders(<CaseFixedVersionEntry entry={entry(["1.27.5"])} personName={() => "Ada Lovelace"} />);
    expect(screen.getByTestId("ctem-case-fixed-version-entry")).toHaveTextContent(/nginx: 1\.27\.4, recorded by Ada Lovelace on .*vendor advisory/);
    expect(screen.getByTestId("ctem-case-fixed-version-sources")).toHaveTextContent("1.27.5");
  });

  it("draws nothing when nobody recorded one", () => {
    renderWithProviders(<CaseFixedVersionEntry entry={{ refusal: null, person: null, named_by_sources: [] }} personName={() => null} />);
    expect(screen.queryByTestId("ctem-case-fixed-version-entry")).toBeNull();
  });
});

describe("a patch case whose fixed version nobody named (UX round 1 on #7374, B6)", () => {
  const device = { name: "web-01", state: "no_data", affected: true, running_versions: [], sources: [], other_products: [] } as unknown as CtemCaseAssetRow;
  const unread = { rows: [device], total: 1, more: 0, affected_count: 1, not_affected_count: 0, ids_only: null, sources_unread: [], open_at_source: 0 } as CtemCaseAssetTable;
  const draw = (fixMissing: boolean, onRecordFix?: () => void) =>
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsCard table={unread} fixMissing={fixMissing} onRecordFix={onRecordFix} />
      </MemoryRouter>,
    );

  it("asks for the version, with its form for who may record it", () => {
    const record = vi.fn();
    draw(true, record);
    expect(screen.getByTestId("ctem-case-asset-closing-decision")).toHaveTextContent("Record the fixed version, so the devices can be compared with it.");
    fireEvent.click(screen.getByTestId("ctem-case-record-fix"));
    expect(record).toHaveBeenCalledOnce();
  });

  it("tells a reader what is missing without the form", () => {
    draw(true);
    expect(screen.getByTestId("ctem-case-asset-closing-decision")).toHaveTextContent("Record the fixed version");
    expect(screen.queryByTestId("ctem-case-record-fix")).toBeNull();
  });

  it("asks to read the devices once the version is known", () => {
    draw(false, vi.fn());
    expect(screen.getByTestId("ctem-case-asset-closing-decision")).toHaveTextContent("Read those devices");
    expect(screen.queryByTestId("ctem-case-record-fix")).toBeNull();
  });
});

describe("a case where no fleet can run", () => {
  const waiting = { state: "remediating", waits_on: { kind: "none" } } as CtemCaseSummary;

  it.each(["unlicensed", "ai_off"])("says the next step instead of a missing check (%s)", (reason) => {
    lock.reason = reason;
    renderWithProviders(<CaseWaitsOnLine c={waiting} ownerName={() => null} />);
    const line = screen.getByTestId("ctem-case-waits-on-line");
    expect(line).toHaveTextContent("Next: apply the fix");
    expect(line).not.toHaveTextContent("No next check");
  });

  it("marks the next step as no warning in the list", () => {
    lock.reason = "unlicensed";
    renderWithProviders(<CaseWaitsOnCell c={waiting} ownerName={() => null} />);
    const cell = screen.getByTestId("ctem-case-waits-on");
    expect(cell).toHaveTextContent("Next: apply the fix");
    expect(cell).toHaveAttribute("data-warning", "false");
  });

  it("tells a reader who may not act that the case waits on a person, never what to do", () => {
    lock.reason = "unlicensed";
    rights.decide = false;
    renderWithProviders(
      <>
        <CaseWaitsOnLine c={waiting} ownerName={() => null} />
        <CaseWaitsOnCell c={waiting} ownerName={() => null} />
      </>,
    );
    expect(screen.getByTestId("ctem-case-waits-on-line")).toHaveTextContent("Waits on a person");
    const cell = screen.getByTestId("ctem-case-waits-on");
    expect(cell).toHaveTextContent(/a person/i);
    expect(cell).not.toHaveTextContent("Next:");
  });

  it("names no missing fleet", () => {
    lock.reason = "unlicensed";
    renderWithProviders(<CaseOwnedBy owner={null} fleets={[]} caseId="c1" />);
    expect(screen.queryByTestId("ctem-case-owner-fleet")).toBeNull();
  });

  it("keeps today's words where a fleet can run", () => {
    renderWithProviders(<CaseWaitsOnLine c={waiting} ownerName={() => null} />);
    expect(screen.getByTestId("ctem-case-waits-on-line")).toHaveTextContent("No next check");
  });
});
