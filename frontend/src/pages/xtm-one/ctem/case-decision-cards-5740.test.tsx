// #5740: the case page shows every open decision card of a case, not only ctem:<x>:<case id> keys.
// One card of each family is drawn in the step it blocks; several cards read as tabs; a waiting card reads
// "Waiting for you" with an Open card link; an answered card reads "Being applied"; the Worked-by row names
// the open cards when no gate waits. #5875: a PIR desk hunt card is a decision of its hunting case (Fix chosen
// step, counted); a PIR desk filing card is related intelligence, listed apart, never counted or waited on.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import type { CtemCaseDecisionCard } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({ byId: {} as Record<string, unknown> }));

vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItem: (id: string | null | undefined) => ({ data: id ? state.byId[id] : undefined, isLoading: false, refetch: vi.fn() }),
}));

const { CaseMobilization } = await import("./CaseMobilization");
const { CaseDecisionCards } = await import("./CaseDecisionCards");
const { CaseWorkCard } = await import("./CaseWorkCard");
const { caseLoopWait } = await import("./case-workers");

function card(over: Partial<CtemCaseDecisionCard>): CtemCaseDecisionCard {
  return { work_item_id: "wi", key: "k", title: "A card", family: "rule_change", waiting: true, asked_at: "2026-12-15T10:00:00Z", deadline: null, ...over };
}

const FOUR = [
  card({ work_item_id: "fault", family: "execution_fault", title: "Injector failed on host-1" }),
  card({ work_item_id: "pir", family: "pir_desk", scope: "filing", title: "Approve the draft" }),
  card({ work_item_id: "gap", family: "detection_gap", title: "Detection gap on T1059" }),
  card({ work_item_id: "rule", family: "rule_change", title: "Deploy rule 42", waiting: false }),
];

beforeEach(() => {
  state.byId = {};
});

describe("CaseMobilization: the open decision cards of a case (#5740)", () => {
  it("draws one card of each family in the step it blocks, as many as the case read lists", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseMobilization caseId="c1" history={[]} tickets={[]} gates={[]} decisions={FOUR} />
      </MemoryRouter>,
    );
    expect(screen.getAllByTestId("ctem-case-decision-card").length + screen.queryAllByTestId("ctem-case-decision-card-tab").length).toBeGreaterThan(0);
    expect(screen.queryByTestId("ctem-case-flow-fix")).toBeNull();
    const related = screen.getByTestId("ctem-case-related-intelligence");
    expect(within(related).getByText("Approve the draft")).toBeInTheDocument();
    expect(within(related).getByRole("button", { name: "Open card" })).toBeInTheDocument();
    expect(within(related).queryByTestId("ctem-case-decision-card")).toBeNull();
    const production = screen.getByTestId("ctem-case-flow-production");
    expect(within(production).getAllByTestId("ctem-case-decision-card-tab")).toHaveLength(2);
    const retest = screen.getByTestId("ctem-case-flow-retest");
    expect(within(retest).getByText("Injector failed on host-1")).toBeInTheDocument();
  });

  it("draws a PIR desk hunt card as a decision of its hunting case, in the Fix chosen step (#5875)", () => {
    const hunt = card({ work_item_id: "hunt", family: "pir_desk", scope: "hunt", title: "Hunt package for APT-X" });
    renderWithProviders(
      <MemoryRouter>
        <CaseMobilization caseId="c1" history={[]} tickets={[]} gates={[]} decisions={[hunt, FOUR[1]]} />
      </MemoryRouter>,
    );
    const fix = screen.getByTestId("ctem-case-flow-fix");
    expect(within(fix).getByText("Hunt package for APT-X")).toBeInTheDocument();
    expect(within(fix).getByTestId("ctem-case-decision-cards-count")).toHaveTextContent("1 decision in this step, 1 waiting for you");
    expect(within(screen.getByTestId("ctem-case-related-intelligence")).getByText("Approve the draft")).toBeInTheDocument();
    expect(caseLoopWait({ state: "remediating", gates: [], caseDecisions: [hunt, FOUR[1]] })).toEqual({
      kind: "decisions",
      count: 1,
      workItemId: "hunt",
      title: "Hunt package for APT-X",
    });
  });

  it("leaves the card out when the case lists no decision", () => {
    const { container } = renderWithProviders(
      <MemoryRouter>
        <CaseMobilization caseId="c1" history={[]} tickets={[]} gates={[]} decisions={[]} />
      </MemoryRouter>,
    );
    expect(container.querySelector('[data-testid="ctem-case-decision-cards"]')).toBeNull();
  });
});

describe("CaseDecisionCards: state and link", () => {
  it("draws the gate step's status row while the card waits, with an Open card link (B3)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1", title: "Deploy rule 7" })]} />
      </MemoryRouter>,
    );
    const record = screen.getByTestId("ctem-case-decision-card-record");
    expect(record).toHaveAttribute("data-status", "waiting");
    expect(screen.getByTestId("ctem-case-decision-card-record-status")).toHaveTextContent("Waiting");
    expect(screen.getByTestId("ctem-case-decision-card-record-wait")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open card" })).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-decision-cards-count")).toHaveTextContent("1 decision in this step, 1 waiting for you");
  });

  it("writes what the card asks only when its item carries no question (B3)", () => {
    state.byId = { w1: { id: "w1", ask: { question: "Send rule 7 to production?" } } };
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1" }), card({ work_item_id: "w2" })]} />
      </MemoryRouter>,
    );
    // The first tab (w1) is the active one: its item asks its own question, so no family line.
    expect(screen.queryByTestId("ctem-case-decision-card-asks")).toBeNull();
  });

  it("reads Being applied once the card is answered and not done", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1", waiting: false })]} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-decision-card-record-status")).toHaveTextContent("Being applied");
    expect(screen.getByTestId("ctem-case-decision-card-applying")).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-decision-cards-count")).toHaveTextContent("none waiting for you");
    // An API older than #7396 serves no answer: the chip stands alone, nobody is named.
    expect(screen.queryByTestId("ctem-case-decision-card-record-by")).toBeNull();
    expect(screen.queryByTestId("ctem-case-decision-card-record-at")).toBeNull();
  });

  it.each([
    ["the person who answered", { answered_by: { id: "Jane Doe", name: "Jane Doe" } }, "Answered by Jane Doe"],
    ["a person when only a raw id is known", { answered_by: { id: "7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d", name: null } }, "Answered by A person"],
    ["a person when nobody is named", { answered_by: null }, "Answered by A person"],
    [
      "who acted on a person's behalf",
      { answered_by: { id: "Jane Doe", name: "Jane Doe" }, acted_by: { id: "CTEM desk", name: "CTEM desk" } },
      "Answered by CTEM desk on behalf of Jane Doe",
    ],
    [
      "an agent with no readable name",
      { answered_by: { id: "Jane Doe", name: "Jane Doe" }, acted_by: { id: "7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d", name: null } },
      "Answered by an agent on behalf of Jane Doe",
    ],
  ] as const)("writes %s and the date beside Being applied (#7396)", (_who, answer, line) => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1", waiting: false, answered_at: "2025-12-15T12:00:00Z", ...answer })]} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-decision-card-record-status")).toHaveTextContent("Being applied");
    expect(screen.getByTestId("ctem-case-decision-card-record-by").textContent).toBe(line);
    expect(screen.getByTestId("ctem-case-decision-card-record-at")).toHaveTextContent(/15.*2025/);
  });

  it("names no answer on a card that still waits (#7396)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1", answered_at: "2025-12-15T12:00:00Z", answered_by: { id: "Jane Doe", name: "Jane Doe" } })]} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-decision-card-record-status")).toHaveTextContent("Waiting");
    expect(screen.queryByTestId("ctem-case-decision-card-record-by")).toBeNull();
  });

  it("draws one tab per card, the waiting one first and named waiting to a screen reader (B1)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards
          decisions={[card({ work_item_id: "a", title: "Applied one", waiting: false }), card({ work_item_id: "b", title: "Open one" })]}
        />
      </MemoryRouter>,
    );
    const tabs = screen.getAllByTestId("ctem-case-decision-card-tab");
    expect(tabs).toHaveLength(2);
    expect(screen.getByRole("tab", { name: /^Open one\s*Waiting for you$/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: /^Applied one$/ })).toBeInTheDocument();
    expect(screen.getAllByTestId("ctem-case-decision-card-tab-waiting")).toHaveLength(1);
    expect(screen.getByRole("tablist", { name: "Decisions in this step" })).toBeInTheDocument();
  });

  it("keeps the selected tab's data-state active under its closed Tip, and moves it on a click (B6)", async () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards
          decisions={[card({ work_item_id: "a", title: "Applied one", waiting: false }), card({ work_item_id: "b", title: "Open one" })]}
        />
      </MemoryRouter>,
    );
    const open = screen.getByRole("tab", { name: /^Open one/ });
    const applied = screen.getByRole("tab", { name: /^Applied one$/ });
    expect(open).toHaveAttribute("data-state", "active");
    expect(applied).toHaveAttribute("data-state", "inactive");
    fireEvent.mouseDown(applied, { button: 0 });
    fireEvent.click(applied);
    await waitFor(() => expect(applied).toHaveAttribute("aria-selected", "true"));
    expect(applied).toHaveAttribute("data-state", "active");
    expect(open).toHaveAttribute("data-state", "inactive");
  });
});

describe("Worked-by: open cards when no gate waits (#5740)", () => {
  it("names the oldest open card and how many more (UX round 1 on #5834, B4)", () => {
    const wait = caseLoopWait({ state: "remediating", gates: [], caseDecisions: FOUR });
    expect(wait).toEqual({ kind: "decisions", count: 2, workItemId: "fault", title: "Injector failed on host-1" });
    const ON = { id: "as2", name: "Work cases", enabled: true, agentId: "a2", agentName: "Triage", fleetId: "f1", fleetName: "CTEM loop" };
    renderWithProviders(
      <MemoryRouter>
        <CaseWorkCard work={{ kind: "on", automations: [ON], last: null }} wait={wait} loopFleetId={null} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("Waits for a person");
    expect(screen.getByTestId("ctem-case-work-decisions")).toHaveTextContent("Waiting for: Injector failed on host-1 and 1 more");
    expect(screen.getByTestId("ctem-case-work-decisions")).not.toHaveTextContent("Approve the draft");
  });

  it("names the one open card alone", () => {
    const wait = caseLoopWait({ state: "remediating", gates: [], caseDecisions: [card({ work_item_id: "p", title: "Deploy rule 9" })] });
    const ON = { id: "as2", name: "Work cases", enabled: true, agentId: "a2", agentName: "Triage", fleetId: "f1", fleetName: "CTEM loop" };
    renderWithProviders(
      <MemoryRouter>
        <CaseWorkCard work={{ kind: "on", automations: [ON], last: null }} wait={wait} loopFleetId={null} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-work-decisions")).toHaveTextContent("Waiting for: Deploy rule 9");
    expect(screen.getByTestId("ctem-case-work-decisions")).not.toHaveTextContent("more");
  });

  it("a waiting gate still wins over the cards", () => {
    const wait = caseLoopWait({
      state: "remediating",
      gates: [],
      otherDecisions: [{ key: "ctem:x:c1", status: "waiting", work_item_id: "g", asked_at: "x", title: "Gate" } as never],
      caseDecisions: FOUR,
    });
    expect(wait.kind).toBe("gate");
  });

  it("a PIR desk filing or legacy card alone is never what the case waits on (#5875 acceptance 7)", () => {
    const pir = card({ work_item_id: "pir", family: "pir_desk", title: "Approve the draft" });
    expect(caseLoopWait({ state: "remediating", gates: [], caseDecisions: [pir] })).toEqual({ kind: "stage", state: "remediating" });
  });

  it("no waiting card falls back to the stage", () => {
    expect(caseLoopWait({ state: "remediating", gates: [], caseDecisions: [card({ waiting: false })] }).kind).toBe("stage");
  });
});
