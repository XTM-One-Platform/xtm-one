// The validation of a case (CTEM-12-UI): run order of each validation
// reference, gate A passed automatically at the fleet's level, a waiting
// validation on the unified work-item decision card (never a CTEM card), a
// stored safe_mode never rendered (#1810), and a case not validated yet leaves
// the card out of the page unless OpenAEV is not connected (#2786).

import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import { CaseLoopProvider } from "./CaseSectionReason";
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import { autoPassReason, checkLacked, checksByStep, chosenOptionLabel, isContradicted, isExposureProof } from "./case-validation";

const state = vi.hoisted(() => ({ items: [] as unknown[], calls: [] as unknown[] }));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: false }) }));
vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItems: (filters: unknown, enabled: boolean) => {
    state.calls.push({ filters, enabled });
    return { data: enabled ? state.items : undefined, isLoading: false, refetch: vi.fn() };
  },
}));
vi.mock("@/components/work-items/WorkItemDecisionCard", () => ({
  WorkItemDecisionCard: ({ inCase }: { inCase?: boolean }) => <div data-testid="unified-decision-card" data-in-case={String(Boolean(inCase))} />,
}));

const { CaseValidation } = await import("./CaseValidation");

function ev(over: Partial<CtemCaseEvent>): CtemCaseEvent {
  return { at: "2026-11-21T10:00:00Z", actor: "system", kind: "gate", issue: null, from: null, to: null, reason: null, evidence: null, ...over };
}

const SAFE = {
  provider: "openaev",
  kind: "validation",
  ref: "sc-1",
  result: "not_exposed" as const,
  at: "2026-11-21T10:00:00Z",
  run_order: ["DMZ web", "Core services"],
};

beforeEach(() => {
  state.items = [];
  state.calls = [];
});

describe("case-validation helpers", () => {
  it("sorts the checks by step, the newest first, the earlier ones apart (#7475)", () => {
    const older = { ...SAFE, ref: "old" };
    const proof = { ...SAFE, ref: "proof", kind: "retest", step: "exposure" as const };
    const past = { ...proof, ref: "past", earlier: true };
    const steps = checksByStep([past, older, SAFE, proof]);
    expect(steps.retest.map((v) => v.ref)).toEqual(["sc-1", "old"]);
    expect(steps.exposure.map((v) => v.ref)).toEqual(["proof"]);
    expect(steps.earlier.map((v) => v.ref)).toEqual(["past"]);
  });

  it("asks for a version only on a case a version settles, for a control host on an open port (#7475)", () => {
    const check = { result: "inconclusive" as const, evidence_type: "validation" };
    expect(checkLacked(check, "patch")).toBe("version");
    expect(checkLacked(check, "close_exposure")).toBe("control");
    expect(checkLacked({ ...check, control: { answered: true } }, "close_exposure")).toBeNull();
    expect(checkLacked(check, "rule")).toBeNull();
    expect(checkLacked({ ...check, result: "failed" }, "patch")).toBeNull();
  });

  it("contradicts the decision that closed the case, not a later one (#7475)", () => {
    const contradiction = { closed_at: "2026-12-20T10:00:00Z" };
    expect(isContradicted("2026-12-20T09:59:00Z", contradiction)).toBe(true);
    expect(isContradicted("2026-12-21T10:00:00Z", contradiction)).toBe(false);
    expect(isContradicted(null, contradiction)).toBe(false);
    expect(isContradicted("2026-12-20T09:59:00Z", null)).toBe(false);
  });

  it("names the fleet as the reason of an automatic pass, never a class of the inject", () => {
    expect(autoPassReason("passed_automatically")).toBe("fleet_runs");
    expect(autoPassReason("waited")).toBeNull();
  });

  it("reads the chosen label from payload.answer, the shape the answer endpoint leaves (ask cleared)", () => {
    const answered = { ask: null, payload: { answer: { option: "A", label: "Run the test that changes the target" } } };
    expect(chosenOptionLabel(answered, "A")).toBe("Run the test that changes the target");
    expect(chosenOptionLabel(answered, "a")).toBe("Run the test that changes the target");
    expect(chosenOptionLabel(answered, "B")).toBeNull();
    expect(chosenOptionLabel({ ask: null, payload: { answer: { option: "A", label: " " } } }, "A")).toBeNull();
  });

  it("falls back to the ask's options, never inventing a label", () => {
    const item = { payload: {}, ask: { options: [{ key: "A", label: "Run it" }, { key: "B", label: "Skip it" }] } };
    expect(chosenOptionLabel(item, "A")).toBe("Run it");
    expect(chosenOptionLabel(item, "C")).toBeNull();
    expect(chosenOptionLabel(undefined, "A")).toBeNull();
    expect(chosenOptionLabel(item, null)).toBeNull();
  });
});

describe("CaseValidation", () => {
  it("shows the run order and gate A passed automatically at the fleet's level, never a stored safe mode", () => {
    const history = [ev({ from: "ctem.validation.non_readonly", to: "passed_automatically", reason: "pin run" })];
    const stored = { ...SAFE, safe_mode: true } as typeof SAFE;
    renderWithProviders(<CaseValidation caseId="c1" validations={[stored]} history={history} />);
    expect(screen.getByTestId("ctem-case-validation-gate").textContent).toContain("The fleet runs this gate without a person");
    expect(screen.queryByTestId("ctem-case-validation-mode")).toBeNull();
    expect(screen.queryByText(/safe mode/i)).toBeNull();
    // Result and run order are chips (#1679), the provider with its logo.
    expect(screen.getByTestId("ctem-case-validation-result").getAttribute("data-tone")).toBe("green");
    expect(screen.getByTestId("ctem-case-validation-provider").textContent).toBe("OpenAEV");
    expect(screen.getByTestId("ctem-case-validation-order").textContent).toBe("1. DMZ web2. Core services");
    expect(screen.getByTestId("ctem-case-validation-order").querySelectorAll("[data-tone]")).toHaveLength(2);
    expect(screen.queryByText(/pin run/)).toBeNull();
    expect(screen.queryByTestId("unified-decision-card")).toBeNull();
    expect(state.calls.every((c) => (c as { enabled: boolean }).enabled === false)).toBe(true);
  });

  it("renders a structured note as markdown, outcome and three bullets shown, the rest behind Details (#4805)", () => {
    const note = "**Validation failed: the port is still open.**\n- Port 443 open on web-01\n- Port 8443 open on web-01\n- TLS 1.0 accepted\n- Scan ran from the DMZ scanner";
    renderWithProviders(<CaseValidation caseId="c1" validations={[{ ...SAFE, note }]} history={[]} />);
    const shown = screen.getByTestId("ctem-case-validation-note");
    expect(shown.querySelector("strong")?.textContent).toBe("Validation failed: the port is still open.");
    expect(shown.querySelectorAll("li")).toHaveLength(3);
    expect(screen.queryByText("Scan ran from the DMZ scanner")).toBeNull();
    fireEvent.click(screen.getByTestId("ctem-case-validation-note-toggle"));
    expect(screen.getByTestId("ctem-case-validation-note-rest").textContent).toContain("Scan ran from the DMZ scanner");
  });

  it("keeps a plain note as it was typed (#4805)", () => {
    renderWithProviders(<CaseValidation caseId="c1" validations={[{ ...SAFE, note: "No exploit path found." }]} history={[]} />);
    expect(screen.getByTestId("ctem-case-validation-note").hasAttribute("data-structured")).toBe(false);
    expect(screen.getByTestId("ctem-case-validation-note").textContent).toBe("No exploit path found.");
  });

  it("shows what a person's validation rests on, a link when it is a web address (UX round 1 on #7374, B3)", () => {
    const mine = (ref: string) => ({ ...SAFE, provider: "manual", kind: "manual", ref });
    const { unmount } = renderWithProviders(<CaseValidation caseId="c1" validations={[mine("Report 12")]} history={[]} />);
    expect(screen.getByTestId("ctem-case-validation-reference")).toHaveTextContent("Reference: Report 12");
    expect(screen.queryByRole("link")).toBeNull();
    unmount();
    renderWithProviders(<CaseValidation caseId="c1" validations={[mine("https://example.com/r/12")]} history={[]} />);
    // The design system link: it says that it opens a new tab, and holds the whole address (UX round 2, B8).
    const link = screen.getByRole("link", { name: "Reference: https://example.com/r/12 (opens in a new tab)" });
    expect(link).toHaveAttribute("href", "https://example.com/r/12");
    expect(link).toHaveAttribute("target", "_blank");
  });

  it("never prints a group the run names only by its raw id (#4805)", () => {
    const raw = { ...SAFE, run_order: ["DMZ web", "3f2b8c1e-9a4d-4e7b-8c21-5d6f7a8b9c0d"] };
    renderWithProviders(<CaseValidation caseId="c1" validations={[raw]} history={[]} />);
    expect(screen.getByTestId("ctem-case-validation-order").textContent).toBe("1. DMZ web");
    expect(screen.queryByText(/3f2b8c1e/)).toBeNull();
  });

  it("renders a waiting validation on the unified decision card", () => {
    // Even an item that names its case: inside the case, the card never offers "Open the case" (#2370).
    const ctem_case = { id: "c1", title: "Case", state: "validating", path: "/ctem/cases/c1" };
    state.items = [{ id: "w1", status: "blocked", needs_human: true, ask: { question: "Run it?", options: [] }, is_company_managed: false, ctem_case }];
    const history = [ev({ from: "ctem.validation.non_readonly", to: "waited" })];
    renderWithProviders(<CaseValidation caseId="c1" validations={[{ ...SAFE, result: "pending" }]} history={history} />);
    expect(screen.getByText("Waiting for a person")).toBeTruthy();
    expect(screen.getByTestId("unified-decision-card").getAttribute("data-in-case")).toBe("true");
    expect(state.calls.some((c) => (c as { filters: { correlation_key: string } }).filters.correlation_key === "ctem:validation:c1")).toBe(true);
    expect(screen.queryByTestId("ctem-case-validation-mode")).toBeNull();
    expect(screen.getByTestId("ctem-case-validation-result").textContent).toBe("Pending");
  });

  it("names the chosen option's label once a person answered, from the closed decision item", () => {
    state.items = [
      {
        id: "w1",
        status: "done",
        needs_human: false,
        ask: null,
        payload: { answer: { option: "A", label: "Run it", question: "Run it?", answered_at: "2026-11-21T10:05:00Z" } },
      },
    ];
    const history = [ev({ from: "ctem.validation.non_readonly", to: "answered", reason: "u1", evidence: "A" })];
    renderWithProviders(
      <CaseValidation caseId="c1" validations={[SAFE]} history={history} personName={(id) => (id === "u1" ? "Ada" : null)} />,
    );
    expect(screen.getByTestId("ctem-case-validation-option").textContent).toBe("Option A: Run it");
    const call = state.calls.find((c) => (c as { enabled: boolean }).enabled) as { filters: { open_only: boolean } };
    expect(call.filters.open_only).toBe(false);
    expect(screen.queryByTestId("unified-decision-card")).toBeNull();
  });

  it("falls back to the option key when the decision item is not visible", () => {
    const history = [ev({ from: "ctem.validation.non_readonly", to: "answered", evidence: "A" })];
    renderWithProviders(<CaseValidation caseId="c1" validations={[SAFE]} history={history} />);
    expect(screen.getByTestId("ctem-case-validation-option").textContent).toBe("Option A");
  });

  it("shows the reported result, the note and what would make an inconclusive pass conclusive (#2466)", () => {
    const row = {
      ...SAFE,
      result: "inconclusive" as const,
      reported_result: "not_exposed" as const,
      conclusive: false,
      evidence_type: "validation",
      note: "Unauthenticated external scan, 0 findings, no version read",
      run_order: undefined,
    };
    renderWithProviders(<CaseValidation caseId="c1" validations={[row]} history={[]} />);
    const badge = screen.getByTestId("ctem-case-validation-result");
    expect(badge.textContent).toBe("Not exposed, not conclusive");
    expect(badge.getAttribute("data-tone")).toBe("neutral");
    expect(screen.getByTestId("ctem-case-validation-note").textContent).toBe("Unauthenticated external scan, 0 findings, no version read");
    expect(screen.getByTestId("ctem-case-validation-hint").textContent).toContain("an authenticated scan or an agent");
    expect(screen.getByTestId("ctem-case-validation-run").querySelector('[data-tone="green"]')).toBeNull();
  });

  it("says a re-test its platform left open is inconclusive, never passed, with no version hint (#6849)", () => {
    const row = {
      ...SAFE,
      provider: "attackiq",
      result: "inconclusive" as const,
      reported_result: "passed" as const,
      conclusive: false,
      evidence_type: "validation",
      run: { state: "running", reported: "inconclusive" },
    };
    renderWithProviders(<CaseValidation caseId="c1" validations={[row]} history={[]} />);
    expect(screen.getByTestId("ctem-case-validation-result").textContent).toBe("Inconclusive");
    expect(screen.queryByTestId("ctem-case-validation-hint")).toBeNull();
  });

  it("says the start of a re-test is not confirmed when its platform gave no answer (#6849)", () => {
    const row = { ...SAFE, provider: "picus", result: "pending" as const, run: { state: "unknown" } };
    renderWithProviders(<CaseValidation caseId="c1" validations={[row]} history={[]} />);
    expect(screen.getByTestId("ctem-case-validation-result").textContent).toBe("Start not confirmed");
  });

  it("keeps a bare Inconclusive with no hint when the reported word or the evidence type is absent", () => {
    renderWithProviders(<CaseValidation caseId="c1" validations={[{ ...SAFE, result: "inconclusive" }]} history={[]} />);
    expect(screen.getByTestId("ctem-case-validation-result").textContent).toBe("Inconclusive");
    expect(screen.queryByTestId("ctem-case-validation-hint")).toBeNull();
  });

  it("says a pass the case was reopened after no longer proves the fix, in no verdict colour (#7343)", () => {
    const at = "2026-12-29T10:00:00Z";
    const { unmount } = renderWithProviders(
      <CaseValidation caseId="c1" validations={[{ ...SAFE, result: "passed", before_reopening: { at } }]} history={[]} />,
    );
    expect(screen.getByTestId("ctem-case-validation-result").textContent).toBe("Passed");
    expect(screen.getByTestId("ctem-case-validation-result").getAttribute("data-tone")).toBe("neutral");
    expect(screen.getByTestId("ctem-case-validation-before-reopening").textContent).toBe("Before the reopening");
    expect(screen.getByTestId("ctem-case-validation-reopened-hint").textContent).toBe("The case was reopened after this check, so it no longer proves the fix.");
    unmount();
    // Reopened for one device: the pass still proves the others.
    renderWithProviders(
      <CaseValidation caseId="c1" validations={[{ ...SAFE, result: "passed", before_reopening: { at, devices: ["lap-b"] } }]} history={[]} />,
    );
    expect(screen.getByTestId("ctem-case-validation-result").getAttribute("data-tone")).toBe("green");
    expect(screen.getByTestId("ctem-case-validation-reopened-hint").textContent).toContain("some of its devices");
  });

  it("asks for no new check on an old pass once a newer one passed (#7343)", () => {
    const old = { ...SAFE, ref: "old", result: "passed" as const, at: "2026-12-28T10:00:00Z", before_reopening: { at: "2026-12-29T10:00:00Z" } };
    const newer = { ...SAFE, ref: "new", result: "passed" as const, at: "2026-12-30T10:00:00Z" };
    renderWithProviders(<CaseValidation caseId="c1" caseState="resolved" validations={[old, newer]} history={[]} />);
    const tones = screen.getAllByTestId("ctem-case-validation-result").map((b) => b.getAttribute("data-tone"));
    expect(tones).toEqual(["green", "neutral"]);
    // One hint, on the old pass alone: what it says stays true whatever was checked since.
    expect(screen.getAllByTestId("ctem-case-validation-reopened-hint").map((h) => h.textContent)).toEqual([
      "The case was reopened after this check, so it no longer proves the fix.",
    ]);
    expect(screen.queryByText(/new check is needed/i)).toBeNull();
  });

  it("renders conclusive, failed and pending rows as before, with no note or hint line", () => {
    const rows = [
      { ...SAFE, ref: "a", result: "passed" as const, conclusive: true, evidence_type: "remediation", note: null },
      { ...SAFE, ref: "b", result: "failed" as const },
      { ...SAFE, ref: "c", result: "pending" as const },
    ];
    renderWithProviders(<CaseValidation caseId="c1" validations={rows} history={[]} />);
    const words = screen.getAllByTestId("ctem-case-validation-result").map((b) => [b.textContent, b.getAttribute("data-tone")]);
    expect(words).toEqual(
      expect.arrayContaining([
        ["Passed", "green"],
        ["Failed", "red"],
        ["Pending", "yellow"],
      ]),
    );
    expect(screen.queryByTestId("ctem-case-validation-note")).toBeNull();
    expect(screen.queryByTestId("ctem-case-validation-hint")).toBeNull();
  });

  it("is left out of the page while the case is not validated and has no scenario (#2786)", () => {
    renderWithProviders(<CaseValidation caseId="c1" validations={[]} history={[]} />);
    expect(screen.queryByTestId("ctem-case-validation")).toBeNull();
  });

  it("says a case not validated yet, with Connect, when OpenAEV is not connected (#2786)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseLoopProvider value={{ sources: { opencrq: true, opencti: true, openaev: false } }}>
          <CaseValidation caseId="c1" validations={[]} history={[]} />
        </CaseLoopProvider>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-validation-empty")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Connect OpenAEV" })).toBeTruthy();
  });

  // #2468: the scenario link, like the threat package's, and its playability.
  const SCENARIO_URL = "https://aev.example.com/tenant-1/admin/scenarios/3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d";

  it("links the scenario in OpenAEV and states it is not playable", () => {
    const scenario = { restricted: false, url: SCENARIO_URL, name: "APT-X", techniques_total: 12, techniques_playable: 1, techniques_missing: 11, playable: false };
    renderWithProviders(<CaseValidation caseId="c1" validations={[]} history={[]} scenario={scenario} />);
    const link = screen.getByTestId("ctem-case-scenario-link");
    expect(link.getAttribute("href")).toBe(SCENARIO_URL);
    expect(link.getAttribute("target")).toBe("_blank");
    const badge = screen.getByTestId("ctem-case-scenario-not-playable").textContent ?? "";
    expect(badge).toContain("1 of 12");
    expect(screen.getByTestId("ctem-case-scenario-untested-reasons").textContent).toContain("11 without a payload");
  });

  it("counts no payload and disabled for safety apart, never 5 without a payload (#5355)", () => {
    const scenario = {
      restricted: false,
      url: SCENARIO_URL,
      name: "APT-X",
      techniques_total: 21,
      techniques_playable: 16,
      techniques_missing: 5,
      techniques_no_payload: 1,
      techniques_disabled: 4,
      techniques_incompatible: 0,
      playable: false,
    };
    renderWithProviders(<CaseValidation caseId="c1" validations={[]} history={[]} scenario={scenario} />);
    const badge = screen.getByTestId("ctem-case-scenario-not-playable").textContent ?? "";
    expect(badge).toContain("16 of 21");
    // The badge stays short (#5355 UX r1); the reasons are a list on their own wrapping line.
    expect(badge).not.toContain("without a payload");
    const reasons = screen.getByTestId("ctem-case-scenario-untested-reasons").textContent ?? "";
    expect(reasons).toBe("1 without a payload and 4 disabled for safety");
    expect(reasons).not.toContain("5 without a payload");
  });

  it("shows no row for a case without a scenario, and no link for a restricted one", () => {
    const { unmount } = renderWithProviders(<CaseValidation caseId="c1" validations={[SAFE]} history={[]} scenario={null} />);
    expect(screen.queryByTestId("ctem-case-validation-scenario")).toBeNull();
    unmount();
    renderWithProviders(
      <CaseValidation caseId="c1" validations={[SAFE]} history={[]} scenario={{ restricted: true, playable: true, techniques_total: 4, techniques_missing: 0 }} />,
    );
    expect(screen.queryByTestId("ctem-case-scenario-link")).toBeNull();
    expect(screen.queryByTestId("ctem-case-validation-scenario")).toBeNull();
  });

  it("never leaves the card blank: the reason shows with a scenario and no validation yet", () => {
    const reason = /prove whether the exposure is real/;
    const playable = { restricted: false, url: SCENARIO_URL, name: "APT-X", techniques_total: 4, techniques_playable: 4, techniques_missing: 0, playable: true };
    const { unmount } = renderWithProviders(<CaseValidation caseId="c1" validations={[]} history={[]} scenario={playable} />);
    expect(screen.getByTestId("ctem-case-scenario-link")).toBeTruthy();
    expect(screen.getByText(reason)).toBeTruthy();
    unmount();
    renderWithProviders(
      <CaseValidation caseId="c1" validations={[]} history={[]} scenario={{ restricted: true, playable: true, techniques_total: 4, techniques_missing: 0 }} />,
    );
    expect(screen.queryByTestId("ctem-case-scenario-link")).toBeNull();
    expect(screen.getByText(reason)).toBeTruthy();
  });

  // #4802: the initial exposure proof is labelled apart from the re-tests, and the next check is shown.
  it("labels an initial exposure proof apart from a re-test, a failed proof read as the exposure it confirms", () => {
    expect(isExposureProof({ evidence_type: "exposure" })).toBe(true);
    expect(isExposureProof({ evidence_type: "validation" })).toBe(false);
    expect(isExposureProof({})).toBe(false);
    const rows = [
      { ...SAFE, ref: "proof", result: "failed" as const, evidence_type: "exposure", run_order: undefined, at: "2026-11-20T10:00:00Z" },
      { ...SAFE, ref: "retest", kind: "retest", result: "failed" as const, evidence_type: "remediation", run_order: undefined },
    ];
    renderWithProviders(<CaseValidation caseId="c1" validations={rows} history={[]} />);
    // #7475: each in its own numbered step, the proof first.
    expect(within(screen.getByTestId("ctem-case-validation-step-exposure")).getByText("Exposure confirmed")).toBeTruthy();
    expect(screen.getByTestId("ctem-case-validation-step-exposure").textContent).toContain("1Exposure proof");
    expect(within(screen.getByTestId("ctem-case-validation-step-retest")).getByText("Failed")).toBeTruthy();
    expect(screen.getByTestId("ctem-case-validation-step-retest").textContent).toContain("2Re-test");
    expect(screen.queryByTestId("ctem-case-validation-step-decision")).toBeNull();
  });

  it("claims no fix on a check that waits after the proof while none was applied (#7475)", () => {
    const rows = [
      { ...SAFE, ref: "proof", result: "failed" as const, evidence_type: "exposure", step: "exposure" as const, at: "2026-12-31T08:00:00Z" },
      { ...SAFE, ref: "scan", kind: "retest", result: "pending" as const, step: "retest" as const, at: "2026-12-31T09:00:00Z" },
    ];
    renderWithProviders(<CaseValidation caseId="c1" validations={rows} history={[]} />);
    const retest = screen.getByTestId("ctem-case-validation-step-retest");
    expect(within(retest).getByText("Re-test")).toBeTruthy();
    expect(within(retest).getAllByTestId("ctem-case-validation-run")).toHaveLength(1);
    expect(screen.getByTestId("ctem-case-validation").textContent).not.toMatch(/after the fix/i);
  });

  it("shows the new proof first, says the old decision is contradicted, and folds the old check (#7475)", () => {
    const rows = [
      { ...SAFE, ref: "old", result: "inconclusive" as const, step: "exposure" as const, earlier: true, note: "Old read", at: "2026-12-18T10:00:00Z" },
      { ...SAFE, ref: "new", result: "failed" as const, evidence_type: "exposure", step: "exposure" as const, at: "2026-12-31T08:00:00Z" },
    ];
    const history = [ev({ from: "ctem.validation.non_readonly", to: "answered", evidence: "B", at: "2026-12-20T09:59:59Z" })];
    const contradiction = { closed_at: "2026-12-20T10:00:00Z", check_at: "2026-12-31T08:00:00Z" };
    renderWithProviders(<CaseValidation caseId="c1" validations={rows} history={history} contradiction={contradiction} />);
    expect(screen.getAllByTestId("ctem-case-validation-run")).toHaveLength(1);
    expect(screen.getByTestId("ctem-case-validation-result").textContent).toBe("Exposure confirmed");
    expect(screen.getByTestId("ctem-case-validation-contradicted").textContent).toContain("contradicts this decision");
    expect(screen.queryByTestId("ctem-case-validation-option")).toBeNull();
    fireEvent.click(screen.getByTestId("ctem-case-validation-decision-toggle"));
    expect(screen.getByTestId("ctem-case-validation-option").textContent).toBe("Option B");
    const earlier = screen.getByTestId("ctem-case-validation-earlier-toggle");
    expect(earlier.textContent).toBe("Earlier checks (1)");
    expect(earlier.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(earlier);
    expect(within(screen.getByTestId("ctem-case-validation-earlier")).getByText("Old read")).toBeTruthy();
  });

  it("opens the page of each check, a device never as its proof, and nothing unsafe (#7475)", () => {
    const link = (id: string, over = {}) => ({ url: `https://aev.example.com/admin/simulations/${id}`, opens: "record" as const, type: "simulation", platform: "openaev", ...over });
    const rows = [
      { ...SAFE, link: link("s-1") },
      { ...SAFE, link: link("s-2") },
      {
        ...SAFE,
        provider: "defender",
        link: { url: "/operations/executions/r-1", opens: "run" as const, type: "run", platform: "xtm_one" },
        device_link: link("d-1", { opens: "device", type: "device", platform: "defender", url: "https://security.example.com/machines/d-1" }),
      },
    ];
    const { unmount } = renderWithProviders(<MemoryRouter><CaseValidation caseId="c1" validations={rows} history={[]} /></MemoryRouter>);
    const opened = screen.getAllByRole("link", { name: "Open in OpenAEV (opens in a new tab)" }).map((a) => a.getAttribute("href"));
    expect(opened).toEqual([link("s-2").url, link("s-1").url]);
    expect(screen.getByRole("link", { name: "Open device (opens in a new tab)" }).getAttribute("href")).toBe("https://security.example.com/machines/d-1");
    expect(screen.getByRole("link", { name: "Read by an agent" }).getAttribute("href")).toBe("/operations/executions/r-1");
    unmount();
    // A label alone, an unsafe address, a viewer who cannot read the platform: no button.
    const none = [{ ...SAFE, ref: "nightly scan" }, { ...SAFE, link: link("x", { url: "javascript:alert(1)" }) }, { ...SAFE, ref: "", restricted: true }];
    renderWithProviders(<CaseValidation caseId="c1" validations={none} history={[]} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByTestId("ctem-case-validation-restricted").textContent).toContain("You cannot read OpenAEV");
  });

  it("draws the scenario button once, on the check that ran it (#7475)", () => {
    const id = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d";
    const check = { ...SAFE, link: { url: SCENARIO_URL, opens: "record" as const, type: "scenario", platform: "openaev" } };
    renderWithProviders(<CaseValidation caseId="c1" validations={[check]} history={[]} scenario={{ restricted: false, scenario_id: id, url: SCENARIO_URL, playable: true }} />);
    expect(screen.getAllByRole("link", { name: /Open scenario in OpenAEV/ })).toHaveLength(1);
    expect(within(screen.getByTestId("ctem-case-validation-run")).getByRole("link")).toBeTruthy();
  });

  // #6700: a proof too old to count confirms nothing, so its badge never contradicts the title and the asset row.
  it.each([
    [false, "Inconclusive", "neutral"],
    [true, "Exposure confirmed", "red"],
    [undefined, "Exposure confirmed", "red"],
  ] as const)("draws a failed exposure proof with conclusive %s as %s", (conclusive, word, tone) => {
    const row = { ...SAFE, result: "failed" as const, evidence_type: "exposure", conclusive, run_order: undefined };
    renderWithProviders(<CaseValidation caseId="c1" validations={[row]} history={[]} />);
    const badge = screen.getByTestId("ctem-case-validation-result");
    expect([badge.textContent, badge.getAttribute("data-tone")]).toEqual([word, tone]);
  });

  it("shows the next check of a validating case, or the stall the sweep raised, and nothing on another state", () => {
    const next_check = { kind: "time" as const, due_at: "2026-12-12T09:00:00Z", action: "re-read the versions", after_sla: false };
    const { unmount } = renderWithProviders(
      <CaseValidation caseId="c1" validations={[SAFE]} history={[]} caseState="validating" nextCheck={next_check} />,
    );
    expect(screen.getByTestId("ctem-case-next-check").textContent).toContain("re-read the versions");
    expect(screen.queryByTestId("ctem-case-validation-stalled")).toBeNull();
    unmount();
    const second = renderWithProviders(
      <CaseValidation caseId="c1" validations={[]} history={[]} caseState="validating" stalledSince="2026-12-10T08:00:00Z" />,
    );
    expect(screen.getByTestId("ctem-case-validation-stalled").textContent).toContain("nothing waits on a person since");
    second.unmount();
    renderWithProviders(<CaseValidation caseId="c1" validations={[SAFE]} history={[]} caseState="resolved" nextCheck={next_check} />);
    expect(screen.queryByTestId("ctem-case-validation-next")).toBeNull();
  });

  it("names each provider as the Integrations catalog does, with its logo, the key only when unknown (#4603)", () => {
    const runs = [
      { ...SAFE, provider: "microsoft_defender_xdr", ref: "d1", kind: "retest", result: "pending" as const },
      { ...SAFE, provider: "intune", ref: "i1", kind: "validation", result: "failed" as const },
      { ...SAFE, provider: "acme_scanner", ref: "a1", kind: "retest", result: "pending" as const },
    ];
    renderWithProviders(<CaseValidation caseId="c1" validations={runs} history={[]} />);
    const providers = screen.getAllByTestId("ctem-case-validation-provider");
    const names = providers.map((p) => p.textContent);
    expect(names).toEqual(expect.arrayContaining(["Microsoft Defender XDR", "Microsoft Intune", "acme_scanner"]));
    expect(names).not.toContain("microsoft_defender_xdr");
    const logoOf = (name: string) => providers.find((p) => p.textContent === name)?.querySelector("img")?.getAttribute("src") ?? "";
    expect(logoOf("Microsoft Defender XDR")).toMatch(/\/logos\/defender\.svg$/);
    expect(logoOf("Microsoft Intune")).toMatch(/\/logos\/intune\.svg$/);
    // An unknown provider keeps a mark: the conventional logo path or the generic glyph, never nothing.
    expect(providers.find((p) => p.textContent === "acme_scanner")?.querySelector("img, svg")).toBeTruthy();
  });

  it("reads a Defender TVM validation under Microsoft Defender XDR with its logo, never the raw key (#5629)", () => {
    const runs = [{ ...SAFE, provider: "microsoft_defender_tvm", ref: "t1", kind: "validation", result: "failed" as const }];
    renderWithProviders(<CaseValidation caseId="c1" validations={runs} history={[]} />);
    const [provider] = screen.getAllByTestId("ctem-case-validation-provider");
    expect(provider.textContent).toBe("Microsoft Defender XDR");
    expect(provider.querySelector("img")?.getAttribute("src") ?? "").toMatch(/\/logos\/defender\.svg$/);
  });
});
