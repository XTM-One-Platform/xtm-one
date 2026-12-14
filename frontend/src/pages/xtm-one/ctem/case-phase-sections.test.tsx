// The Decisions card of the case page (#2798, #5128): the scoping gate, the
// evidence requests and the end-of-loop closes in one card, no Scoping card (Sam,
// 12 Dec 2026: the case notes stay the log, the header says the why); the card is
// left out while it holds nothing (#2786).

import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import type { CtemCaseEvent, CtemCaseGateRecord } from "@/hooks/api/useCtemCasesApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({ byId: {} as Record<string, unknown> }));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, user: { ctem_access: null } }) }));
vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItem: (id: string | null | undefined) => ({ data: id ? state.byId[id] : undefined, isLoading: false, refetch: vi.fn() }),
  useWorkItems: () => ({ data: undefined, isLoading: false, refetch: vi.fn() }),
}));
vi.mock("@/components/work-items/WorkItemDecisionCard", () => ({
  WorkItemDecisionCard: ({ item }: { item: { id: string } }) => <div data-testid="unified-decision-card" data-item={item.id} />,
}));

const { CaseDecisions, evidenceRequests, isCaseDecision } = await import("./CasePhaseSections");
const { isClosureDecision, isScopingDecision } = await import("./CaseWaitingGates");

function rec(over: Partial<CtemCaseGateRecord>): CtemCaseGateRecord {
  return {
    key: "ctem.scoping.not_relevant",
    phase: "prioritization",
    status: "waiting",
    asked_at: "2026-11-28T06:00:00Z",
    asked_of: { type: "admins", name: null },
    asked_by_agent: null,
    deadline: null,
    answered_at: null,
    answered_by: null,
    surface: null,
    option: null,
    comment: null,
    reason: null,
    passed_at: null,
    wait_seconds: 600,
    decision_id: null,
    work_item_id: "wi-scope",
    decision_filed: true,
    recorded_on_case: true,
    next: null,
    ...over,
  };
}

function ev(over: Partial<CtemCaseEvent>): CtemCaseEvent {
  return { at: "2026-11-28T07:00:00Z", kind: "evidence_request", to: "open", reason: "confirm polkit version", evidence: "39 Linux servers", ...over } as CtemCaseEvent;
}

const OPEN = (id: string) => ({ id, status: "blocked", needs_human: true, ask: { question: "Close?", options: [] } });

beforeEach(() => {
  state.byId = {};
});

describe("Which decisions the Decisions card owns (#2798, #5128)", () => {
  it("takes the scoping gate, the evidence decisions and the end-of-loop closes, never another section's gate", () => {
    expect(isScopingDecision(rec({}))).toBe(true);
    expect(isScopingDecision(rec({ key: "ctem:evidence", phase: null }))).toBe(true);
    expect(isClosureDecision(rec({ key: "ctem.close_without_retest", phase: "validation" }))).toBe(true);
    expect(isCaseDecision(rec({}))).toBe(true);
    expect(isCaseDecision(rec({ key: "ctem.accept_risk", phase: "remediation" }))).toBe(true);
    expect(isCaseDecision(rec({ key: "ctem.analyst_review" }))).toBe(false);
    expect(isCaseDecision(rec({ key: "ctem.mobilize", phase: "remediation" }))).toBe(false);
  });
});

describe("evidenceRequests (#2798)", () => {
  it("keeps one request per fact with its newest status", () => {
    const history = [ev({}), ev({ at: "2026-11-28T08:00:00Z", to: "answered", evidence: null }), ev({ reason: "confirm kernel", evidence: "web-01" })];
    expect(evidenceRequests(history)).toEqual([
      { what: "confirm polkit version", assets: "39 Linux servers", status: "answered", at: "2026-11-28T08:00:00Z" },
      { what: "confirm kernel", assets: "web-01", status: "open", at: "2026-11-28T07:00:00Z" },
    ]);
    expect(evidenceRequests(undefined)).toEqual([]);
  });

  it("lists a request the platform closed as closed, its assets kept, never the stored marker (#4352)", () => {
    const history = [ev({}), ev({ at: "2026-11-28T08:00:00Z", actor: "system", to: "answered", evidence: "obsolete: case closed by the platform" })];
    expect(evidenceRequests(history)).toEqual([
      { what: "confirm polkit version", assets: "39 Linux servers", status: "closed", at: "2026-11-28T08:00:00Z" },
    ]);
  });

  it("reads the history newest first, as the API serves it: the newest event of each request wins (#4352)", () => {
    const history = [
      ev({ at: "2026-11-28T20:18:34Z", actor: "system", to: "answered", evidence: "obsolete: case closed by the platform" }),
      ev({ at: "2026-11-28T19:38:00Z", reason: "confirm kernel", to: "answered", evidence: null }),
      ev({ at: "2026-11-28T19:28:00Z", reason: "confirm kernel", evidence: "web-01" }),
      ev({ at: "2026-11-28T19:18:00Z" }),
    ];
    expect(evidenceRequests(history)).toEqual([
      { what: "confirm polkit version", assets: "39 Linux servers", status: "closed", at: "2026-11-28T20:18:34Z" },
      { what: "confirm kernel", assets: "web-01", status: "answered", at: "2026-11-28T19:38:00Z" },
    ]);
  });
});

describe("Decisions card (#2798, #5128)", () => {
  it("answers the waiting scoping gate in place", () => {
    state.byId["wi-scope"] = OPEN("wi-scope");
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisions state="waiting_decision" gates={[rec({})]} history={[]} />
      </MemoryRouter>,
    );
    const card = screen.getByTestId("ctem-case-decisions");
    expect(card).toHaveTextContent("Decisions");
    expect(within(card).getByTestId("ctem-case-waiting-gate")).toHaveTextContent("Close at scoping as not relevant");
    expect(within(card).getByTestId("unified-decision-card").getAttribute("data-item")).toBe("wi-scope");
  });

  it("answers a waiting close without re-test in the same card", () => {
    state.byId["wi-close"] = OPEN("wi-close");
    const gates = [rec({ key: "ctem.close_without_retest", phase: "validation", work_item_id: "wi-close" })];
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisions state="waiting_decision" gates={gates} history={[]} />
      </MemoryRouter>,
    );
    expect(within(screen.getByTestId("ctem-case-decisions")).getByTestId("unified-decision-card").getAttribute("data-item")).toBe("wi-close");
  });

  it("lists the evidence requests with their assets", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisions state="analyzing" gates={[]} history={[ev({})]} />
      </MemoryRouter>,
    );
    const row = screen.getByTestId("ctem-case-evidence-request");
    expect(row.getAttribute("data-status")).toBe("open");
    expect(row).toHaveTextContent("Evidence requested");
    expect(row).toHaveTextContent("confirm polkit version");
    expect(row).toHaveTextContent("On 39 Linux servers");
  });

  it("shows the decided scoping close and the decided closes as records, by their short names", () => {
    const gates = [
      rec({ status: "passed_automatically", passed_at: "2026-11-28T06:30:00Z", work_item_id: null }),
      rec({ key: "ctem.accept_risk", phase: "remediation", status: "passed_automatically", passed_at: "2026-11-28T07:00:00Z", work_item_id: null }),
      rec({ key: "ctem.close_without_retest", phase: "validation", status: "passed_automatically", passed_at: "2026-11-28T07:05:00Z", work_item_id: null }),
    ];
    renderWithProviders(
      <MemoryRouter>
        <CaseDecisions state="resolved" gates={gates} history={[]} />
      </MemoryRouter>,
    );
    expect(screen.getAllByTestId("ctem-case-decision-record")).toHaveLength(3);
    expect(screen.queryByTestId("ctem-case-waiting-gate")).toBeNull();
    const lines = screen.getAllByTestId("ctem-case-decision-record-line").map((line) => line.textContent ?? "");
    expect(lines.some((line) => line.startsWith("Accept risk"))).toBe(true);
    expect(lines.some((line) => line.startsWith("Close without re-test"))).toBe(true);
    expect(screen.queryByText("Accept a residual risk beyond the policy cap")).toBeNull();
  });

  it("is left out while it holds nothing, never an empty card", () => {
    const { container } = renderWithProviders(
      <MemoryRouter>
        <CaseDecisions state="analyzing" gates={[rec({ key: "ctem.analyst_review" })]} history={[]} />
      </MemoryRouter>,
    );
    expect(container.querySelector("[data-testid='ctem-case-decisions']")).toBeNull();
  });
});

describe("No Scoping card and no run link in the CTEM pages (#5128)", () => {
  const dir = join(process.cwd(), "src/pages/xtm-one");
  const sources = [
    ...readdirSync(join(dir, "ctem")).map((name) => join(dir, "ctem", name)),
    join(dir, "CtemCaseDetail.tsx"),
  ].filter((path) => /\.tsx?$/.test(path) && !/\.test\.tsx?$/.test(path));

  it("draws no Scoping section testid on any case", () => {
    expect(sources.filter((path) => readFileSync(path, "utf8").includes('"ctem-case-scoping'))).toEqual([]);
  });

  it("draws no 'Open the run' anywhere", () => {
    expect(sources.filter((path) => readFileSync(path, "utf8").includes('"Open the run"'))).toEqual([]);
  });

  it("has every word of the card in the four catalogs", () => {
    const keys = [
      "Decisions",
      "Accept risk",
      "Close without re-test",
      "Close at scoping as not relevant",
      "Evidence requested",
      "Evidence received",
      "Evidence request closed",
      "Evidence requests",
      "On {assets}",
    ];
    for (const catalog of [en, fr, es, ja] as Record<string, string>[])
      for (const key of keys) expect(catalog[key], `${key} is in every catalog`).toBeTruthy();
  });
});
