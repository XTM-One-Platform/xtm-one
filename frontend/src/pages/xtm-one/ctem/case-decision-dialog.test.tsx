// "Open the decision" never leaves the case (#3021, Sam 29 Nov 2026): on the
// case page every entry (the gate record, the "Waits for a decision" line, the
// Worked-by card) opens the work item in the detail dialog over the case, the
// pathname unchanged and `?decision=<id>` added; closing returns to the case.
// Off the case page (no provider) the entries keep their link to Work items.
// The link keeps the brand colour once visited.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import type { CtemCaseGateRecord } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({
  byId: {} as Record<string, unknown>,
  dialog: [] as Array<{ itemId: string | null; inCase: boolean }>,
}));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, user: { ctem_access: null } }) }));
vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItem: (id: string | null | undefined) => ({ data: id ? state.byId[id] : undefined, isLoading: false, refetch: vi.fn() }),
  useWorkItems: () => ({ data: undefined, isLoading: false, refetch: vi.fn() }),
}));
vi.mock("@/components/work-items/WorkItemDetailDialog", () => ({
  WorkItemDetailDialog: ({ itemId, onClose, inCase }: { itemId: string | null; onClose: () => void; inCase?: boolean }) => {
    state.dialog.push({ itemId, inCase: !!inCase });
    return itemId ? (
      <div role="dialog" data-testid="work-item-dialog" data-item={itemId}>
        <button type="button" onClick={onClose}>
          close
        </button>
      </div>
    ) : null;
  },
}));

const { CaseDecisionDialogProvider } = await import("./CaseDecisionDialog");
const { GateDecisionRecord } = await import("./GateDecisionRecord");
const { CaseWaitingGates } = await import("./CaseWaitingGates");
const { CaseWorkCard } = await import("./CaseWorkCard");
const { caseLoopWait } = await import("./case-workers");

function rec(over: Partial<CtemCaseGateRecord>): CtemCaseGateRecord {
  return {
    key: "ctem.close_without_retest",
    phase: null,
    status: "answered",
    asked_at: "2026-11-26T06:00:00Z",
    asked_of: { type: "user", id: "u1", name: "Jane Doe" },
    asked_by_agent: null,
    deadline: null,
    answered_at: "2026-11-26T07:00:00Z",
    answered_by: null,
    surface: null,
    option: { key: "A", label: "Close it" },
    comment: null,
    reason: null,
    passed_at: null,
    wait_seconds: 600,
    decision_id: null,
    work_item_id: "wi-1",
    decision_filed: true,
    recorded_on_case: true,
    next: null,
    ...over,
  };
}

const CASE = "/ctem/cases/c1";

function Location() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

function renderOnCase(ui: ReactNode, entry = CASE) {
  renderWithProviders(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/ctem/cases/:id" element={<CaseDecisionDialogProvider caseId="c1">{ui}</CaseDecisionDialogProvider>} />
        <Route path="/operations/*" element={<p data-testid="work-items-page">work items</p>} />
      </Routes>
      <Location />
    </MemoryRouter>,
  );
}

const location = () => screen.getByTestId("location").textContent ?? "";

beforeEach(() => {
  state.byId = {};
  state.dialog = [];
});

describe("a decision opened on the case page", () => {
  it("opens the decision record's link in the dialog over the case and closes back to it", async () => {
    renderOnCase(<GateDecisionRecord record={rec({})} />);
    // The field's label icon names the dialog, never a page away (UX round 1 on #3025, B1).
    expect(screen.getByTestId("ctem-gate-record-decision").querySelector("dt")).toHaveAttribute("data-icon", "maximize-2");
    fireEvent.click(screen.getByRole("button", { name: "Open the decision" }));
    await waitFor(() => expect(location()).toBe(`${CASE}?decision=wi-1`));
    expect(screen.getByTestId("work-item-dialog")).toHaveAttribute("data-item", "wi-1");
    expect(state.dialog[state.dialog.length - 1]).toEqual({ itemId: "wi-1", inCase: true });
    expect(screen.queryByTestId("work-items-page")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "close" }));
    await waitFor(() => expect(location()).toBe(CASE));
    expect(screen.queryByTestId("work-item-dialog")).toBeNull();
  });

  it("reopens the dialog from the URL (Back, a shared link)", () => {
    renderOnCase(<GateDecisionRecord record={rec({})} />, `${CASE}?decision=wi-1`);
    expect(screen.getByTestId("work-item-dialog")).toHaveAttribute("data-item", "wi-1");
  });

  it("opens the waiting line's decision over the case when its card cannot render on the page", async () => {
    renderOnCase(
      <CaseWaitingGates state="waiting_decision" gates={[rec({ status: "waiting", answered_at: null, option: null, work_item_id: "wi-hidden" })]} history={[]} />,
    );
    const open = screen.getByTestId("ctem-case-waiting-gate-open");
    expect(open.tagName).toBe("BUTTON");
    fireEvent.click(open);
    await waitFor(() => expect(location()).toBe(`${CASE}?decision=wi-hidden`));
  });

  it("opens the Worked-by card's decision over the case", async () => {
    const wait = caseLoopWait({ state: "waiting_decision", gates: [rec({ status: "waiting", answered_at: null, option: null, work_item_id: "wi-hidden" })] });
    const ON = { id: "as2", name: "Work cases", enabled: true, agentId: "a2", agentName: "Triage", fleetId: "f1", fleetName: "CTEM loop" };
    renderOnCase(<CaseWorkCard work={{ kind: "on", automations: [ON], last: null }} wait={wait} loopFleetId={null} />);
    fireEvent.click(screen.getByRole("button", { name: "Open the decision" }));
    await waitFor(() => expect(location()).toBe(`${CASE}?decision=wi-hidden`));
  });

  it("keeps the link to Work items off the case page", () => {
    renderWithProviders(
      <MemoryRouter>
        <GateDecisionRecord record={rec({})} />
      </MemoryRouter>,
    );
    const link = screen.getByRole("link", { name: "Open the decision" });
    expect(link.getAttribute("href")).toContain("wi-1");
    expect(screen.getByTestId("ctem-gate-record-decision").querySelector("dt")).toHaveAttribute("data-icon", "external-link");
  });
});
