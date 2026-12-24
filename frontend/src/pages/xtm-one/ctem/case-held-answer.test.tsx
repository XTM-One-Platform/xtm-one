// A held answer (#6580) on the case page: the platform recorded it and applies nothing yet, so no part of the page says
// the case still waits for the person who has just answered. The whole Decisions block and the Worked-by card read the
// same state; a gate that still waits beside a held one keeps the waiting title, and a close that asks for another
// scope still waits for its person.

import { act, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { CtemCaseDecisionCard, CtemCaseGateRecord } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({ byId: {} as Record<string, unknown> }));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, user: { ctem_access: null } }) }));
vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItem: (id: string | null | undefined) => ({ data: id ? state.byId[id] : undefined, isLoading: false, refetch: vi.fn() }),
}));
vi.mock("@/components/work-items/WorkItemDecisionCard", () => ({
  WorkItemDecisionCard: ({ item }: { item: { id: string } }) => <div data-testid="unified-decision-card" data-item={item.id} />,
}));

const { CaseDecisions } = await import("./CasePhaseSections");
const { CaseWorkCard } = await import("./CaseWorkCard");
const { caseLoopWait } = await import("./case-workers");
const { clearGateAnswer, gatesAnsweredPhase, recordGateAnswer, recordGateHeld, useHeldGates } = await import("./gate-applying");

const ON = { id: "as1", name: "Work cases", enabled: true, agentId: "a1", agentName: "Loop Orchestrator", fleetId: "f1", fleetName: "CTEM loop" };

function rec(over: Partial<CtemCaseGateRecord> = {}): CtemCaseGateRecord {
  return {
    key: "ctem.close_without_retest",
    title: "Close the case?",
    phase: null,
    status: "waiting",
    asked_at: "2026-12-24T10:00:00Z",
    asked_of: { type: "user", id: "u1", name: "Ada" },
    asked_by_agent: null,
    deadline: "2026-12-26T10:00:00Z",
    answered_at: null,
    answered_by: null,
    surface: null,
    option: null,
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

const OTHER = rec({ key: "ctem.accept_risk", title: "Accept the risk?", work_item_id: "wi-2", asked_at: "2026-12-24T09:00:00Z" });

function item(id: string, notApplied?: string) {
  const answer = notApplied ? { option: "close", label: "Close", answered_by: "Ada", answered_at: "2026-12-24T10:05:00Z", not_applied: notApplied } : undefined;
  return { id, status: "blocked", needs_human: true, ask: { question: "Close?", options: [] }, payload: answer ? { answer } : {} };
}

/** The Worked-by card over the Decisions card, wired as the case page wires them. */
function Page({ gates, cards }: { gates: CtemCaseGateRecord[]; cards?: CtemCaseDecisionCard[] }) {
  const wait = caseLoopWait({ state: "waiting_decision", gates, caseDecisions: cards, heldGates: useHeldGates() });
  return (
    <MemoryRouter>
      <CaseWorkCard work={{ kind: "on", automations: [ON], last: null }} wait={wait} loopFleetId={null} />
      <CaseDecisions state="waiting_decision" gates={gates} history={[]} />
    </MemoryRouter>
  );
}

beforeEach(() => {
  state.byId = {};
  for (const id of ["wi-1", "wi-2"]) {
    clearGateAnswer(id);
    recordGateHeld(id, false);
  }
});

describe("the case page while an answer is held (#6580)", () => {
  it.each(["stale_evidence", "stale_target"])("says it is recorded and waits for nobody: %s", (reason) => {
    state.byId["wi-1"] = item("wi-1", reason);
    const { container } = renderWithProviders(<Page gates={[rec()]} />);

    const block = screen.getByTestId("ctem-case-waiting-gates");
    expect(within(block).getByText("Answer recorded, not applied yet")).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-waiting-gate")).toHaveTextContent("Decision recorded: Close the case?");
    expect(screen.getByTestId("ctem-case-waiting-gate-decision-record-status")).toHaveTextContent(/^Answer recorded$/);
    // The card stays, with the answer and Change the answer.
    expect(screen.getByTestId("unified-decision-card")).toBeInTheDocument();

    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("Answer recorded, not applied yet");
    expect(screen.getByTestId("ctem-case-work-gate-held")).toHaveTextContent("Decision recorded: Close the case?");
    expect(screen.queryByRole("button", { name: "Answer on this page" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open the decision" })).toBeNull();

    expect(container.textContent).not.toMatch(/Waits for|Waiting|Asked of|Deadline/);
  });

  it("still waits when the words of a close ask for another scope", () => {
    state.byId["wi-1"] = item("wi-1", "rescope_requested");
    renderWithProviders(<Page gates={[rec()]} />);
    expect(screen.getByTestId("ctem-case-waiting-gates")).toHaveTextContent("Waits for a decision");
    expect(screen.getByTestId("ctem-case-waiting-gate")).toHaveTextContent("Waits for Ada: Close the case?");
    expect(screen.getByTestId("ctem-case-waiting-gate-decision-record-status")).toHaveTextContent("Waiting");
    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("Waits for a person");
    expect(screen.getByRole("button", { name: "Answer on this page" })).toBeInTheDocument();
  });

  it("keeps the waiting title while another gate waits, each line with its own state", () => {
    state.byId["wi-1"] = item("wi-1", "stale_evidence");
    state.byId["wi-2"] = item("wi-2");
    renderWithProviders(<Page gates={[rec(), OTHER]} />);
    expect(screen.getByTestId("ctem-case-waiting-gates")).toHaveTextContent("Waits for a decision");
    expect(screen.getAllByTestId("ctem-case-waiting-gate").map((line) => line.textContent)).toEqual([
      "Waits for Ada: Accept the risk?",
      "Decision recorded: Close the case?",
    ]);
    // The held gate is the newest, yet the Worked-by card names the one a person still has to answer.
    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("Waits for a person");
    expect(screen.getByTestId("ctem-case-work-gate")).toHaveTextContent("Waiting for: Accept the risk?");
  });

  it("names an open decision card before a held gate", () => {
    const card = { work_item_id: "wi-card", key: "k", title: "Deploy rule 7", family: "rule_change", waiting: true, asked_at: null, deadline: null } as CtemCaseDecisionCard;
    const input = { state: "waiting_decision", gates: [rec()], heldGates: new Set(["wi-1"]) } as const;
    expect(caseLoopWait({ ...input, caseDecisions: [card] })).toMatchObject({ kind: "decisions", workItemId: "wi-card" });
    expect(caseLoopWait(input)).toEqual({ kind: "gate", gate: "ctem.close_without_retest", workItemId: "wi-1", title: "Close the case?", held: true });
  });

  it("reads being applied once another answer is sent on the held card", () => {
    state.byId["wi-1"] = item("wi-1", "stale_evidence");
    renderWithProviders(<Page gates={[rec()]} />);
    act(() => recordGateAnswer("wi-1", "Approve"));
    expect(gatesAnsweredPhase(["wi-1"])).toBe("applying");
    expect(screen.getByTestId("ctem-case-waiting-gates")).toHaveTextContent("Decision being applied");
    expect(screen.queryByTestId("ctem-case-work-gate-held")).toBeNull();
  });
});
