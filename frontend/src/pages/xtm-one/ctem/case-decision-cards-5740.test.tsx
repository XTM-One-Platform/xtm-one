// #5740: the case page shows every open decision card of a case, not only ctem:<x>:<case id> keys.
// One card of each family is drawn in the step it blocks; several cards read as tabs; a waiting card reads
// "Waiting for you" with an Open card link; an answered card reads "Being applied"; the Worked-by row names
// the open cards when no gate waits.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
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
  card({ work_item_id: "pir", family: "pir_desk", title: "Approve the draft" }),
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
    const fix = screen.getByTestId("ctem-case-flow-fix");
    expect(within(fix).getByText("Approve the draft")).toBeInTheDocument();
    const production = screen.getByTestId("ctem-case-flow-production");
    expect(within(production).getAllByTestId("ctem-case-decision-card-tab")).toHaveLength(2);
    const retest = screen.getByTestId("ctem-case-flow-retest");
    expect(within(retest).getByText("Injector failed on host-1")).toBeInTheDocument();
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
  it("reads Waiting for you with an Open card link while the card waits", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1", title: "Deploy rule 7" })]} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-decision-card-state")).toHaveTextContent("Waiting for you");
    expect(screen.getByRole("button", { name: "Open card" })).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-decision-cards-count")).toHaveTextContent("1 decision on this case, 1 waiting for you");
  });

  it("reads Being applied once the card is answered and not done", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards decisions={[card({ work_item_id: "w1", waiting: false })]} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-decision-card-state")).toHaveTextContent("Being applied");
    expect(screen.getByTestId("ctem-case-decision-card-applying")).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-decision-cards-count")).toHaveTextContent("none waiting for you");
  });

  it("draws one tab per card when a step holds several, the waiting one first", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisionCards
          decisions={[card({ work_item_id: "a", title: "Applied one", waiting: false }), card({ work_item_id: "b", title: "Open one" })]}
        />
      </MemoryRouter>,
    );
    const tabs = screen.getAllByTestId("ctem-case-decision-card-tab");
    expect(tabs).toHaveLength(2);
    expect(screen.getByRole("tab", { name: "Open one" })).toHaveAttribute("aria-selected", "true");
  });
});

describe("Worked-by: open cards when no gate waits (#5740)", () => {
  it("names the count of open cards", () => {
    const wait = caseLoopWait({ state: "remediating", gates: [], caseDecisions: FOUR });
    expect(wait).toEqual({ kind: "decisions", count: 3, workItemId: "fault" });
    const ON = { id: "as2", name: "Work cases", enabled: true, agentId: "a2", agentName: "Triage", fleetId: "f1", fleetName: "CTEM loop" };
    renderWithProviders(
      <MemoryRouter>
        <CaseWorkCard work={{ kind: "on", automations: [ON], last: null }} wait={wait} loopFleetId={null} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("Waits for a person");
    expect(screen.getByTestId("ctem-case-work-decisions")).toHaveTextContent("Waits for 3 decisions");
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

  it("no waiting card falls back to the stage", () => {
    expect(caseLoopWait({ state: "remediating", gates: [], caseDecisions: [card({ waiting: false })] }).kind).toBe("stage");
  });
});
