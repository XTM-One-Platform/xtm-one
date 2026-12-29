// SPDX-License-Identifier: Apache-2.0
// A New case waiting in the CTEM loop's catch-up backlog says its place (#2811):
// the cases list's Waits on cell, its sort and CSV, and the case page's loop line.

import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseCatchUp, CtemCaseRun } from "@/hooks/api/useCtemCasesApi";
import CtemCases from "../CtemCases";
import { CaseWorkCard } from "./CaseWorkCard";
import { CatchUpCell } from "./CatchUpCell";
import { caseCatchUp, caseCatchUpAsked, caseCatchUpCsv, caseCatchUpHint, caseCatchUpLabel, caseCatchUpSort } from "./case-catch-up";
import { caseLoopWait, type CaseAutomation } from "./case-workers";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn() },
}));

const get = vi.mocked(api.get);
afterEach(() => get.mockReset());

const PLACE: CtemCaseCatchUp = { position: 260, backlog: 294, batch_size: 100, passes_ahead: 2, sweep_seconds: 3600, asked_before: 0 };
const t = (key: string, values?: Record<string, string | number>) =>
  values ? `${key} ${Object.entries(values).map(([k, v]) => `${k}=${v}`).join(",")}` : key;

describe("caseCatchUp", () => {
  it("reads the queued place of a New case", () => {
    const reading = caseCatchUp({ state: "new", catch_up: PLACE });
    expect(reading).toEqual({ kind: "queued", place: PLACE });
    expect(caseCatchUpLabel(reading, t)).toBe("CTEM loop: queued {position}/{backlog} position=260,backlog=294");
    expect(caseCatchUpHint(reading, t)).toBe(
      "Asked in about {count, plural, one {# pass} other {# passes}}. count=2 Most urgent first: severity, then SLA.",
    );
    expect(caseCatchUpCsv(reading)).toBe("queued 260/294");
    expect(caseCatchUpAsked(reading, t)).toBeNull();
  });

  it("says the next pass when no full pass is ahead", () => {
    const reading = caseCatchUp({ state: "new", catch_up: { ...PLACE, position: 3, passes_ahead: 0 } });
    expect(caseCatchUpHint(reading, t)).toBe("Asked by the next pass. Most urgent first: severity, then SLA.");
  });

  it("counts the asks already made with no run", () => {
    const reading = caseCatchUp({ state: "new", catch_up: { ...PLACE, asked_before: 2 } });
    expect(caseCatchUpAsked(reading, t)).toBe("Asked {count, plural, one {# time} other {# times}}, no run yet count=2");
  });

  it("warns on spent asks, and reads nothing on a case with neither", () => {
    expect(caseCatchUp({ state: "new", catch_up_spent: true })).toEqual({ kind: "spent" });
    expect(caseCatchUpLabel({ kind: "spent" }, t)).toBe("Not queued: asks spent");
    expect(caseCatchUpCsv({ kind: "spent" })).toBe("asks spent");
    expect(caseCatchUp({ state: "new" })).toEqual({ kind: "none" });
    expect(caseCatchUpLabel({ kind: "none" }, t)).toBeNull();
  });

  it("reads nothing on a case past New", () => {
    expect(caseCatchUp({ state: "waiting_decision", catch_up: PLACE })).toEqual({ kind: "none" });
  });

  it("sorts queued cases in backlog order, before the spent ones", () => {
    const at = (position: number) => caseCatchUpSort({ kind: "queued", place: { ...PLACE, position } });
    expect(at(9) < at(260)).toBe(true);
    expect(at(260) < caseCatchUpSort({ kind: "spent" })).toBe(true);
    expect(caseCatchUpSort({ kind: "none" })).toBe("");
  });
});

const ON: CaseAutomation = { id: "as2", name: "Work cases", enabled: true, agentId: "a2", agentName: "Triage", fleetId: "f1", fleetName: "CTEM loop" };
const LAST: CtemCaseRun = {
  id: "r9",
  agent_id: "a2",
  agent_name: "Triage",
  status: "completed",
  created_at: "2026-11-24T10:00:00Z",
  completed_at: "2026-11-24T10:04:00Z",
  outcome: "ok",
};

function renderCard(catchUp: Parameters<typeof caseCatchUp>[0]) {
  const wait = caseLoopWait({ state: "new", gates: [], catchUp: caseCatchUp(catchUp) });
  return renderWithProviders(
    <MemoryRouter>
      <CaseWorkCard work={{ kind: "on", automations: [ON], last: LAST }} wait={wait} loopFleetId={null} />
    </MemoryRouter>,
  );
}

describe("the case page's loop line", () => {
  it("says the queued place, the estimated pass and the order rule", () => {
    renderCard({ state: "new", catch_up: PLACE });
    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("CTEM loop: queued 260/294");
    expect(screen.getByTestId("ctem-case-work-catch-up")).toHaveTextContent("Asked in about 2 passes. Most urgent first: severity, then SLA.");
  });

  it("adds the re-ask count when the loop already asked", () => {
    renderCard({ state: "new", catch_up: { ...PLACE, asked_before: 2 } });
    expect(screen.getByTestId("ctem-case-work-catch-up")).toHaveTextContent("Asked 2 times, no run yet.");
  });

  it("warns when the asks are spent", () => {
    renderCard({ state: "new", catch_up_spent: true });
    const state = screen.getByTestId("ctem-case-work-state");
    expect(state).toHaveTextContent("Not queued: asks spent");
    expect(state).toHaveAttribute("data-catch-up", "spent");
  });

  it("keeps the stage line on a New case outside the backlog", () => {
    renderCard({ state: "new" });
    expect(screen.getByTestId("ctem-case-work-state")).toHaveTextContent("Waits for the case to start");
    expect(screen.queryByTestId("ctem-case-work-catch-up")).toBeNull();
  });
});

function row(over: Record<string, unknown>) {
  return {
    id: String(over.id),
    title: String(over.title),
    state: "new",
    priority: "high",
    vertical: "cyber",
    owner_user_id: null,
    issue_count: 1,
    restricted_issue_count: 0,
    asset_count: 1,
    primary_asset_count: 0,
    kev_count: 0,
    max_cvss: null,
    max_epss: null,
    first_seen_at: null,
    created_at: "2026-11-27T10:00:00Z",
    updated_at: "2026-11-27T10:00:00Z",
    state_since: "2026-11-27T10:00:00Z",
    details_unavailable: [],
    waiting_on: null,
    stalled_since: null,
    ...over,
  };
}

describe("the catch-up cell's tooltip", () => {
  it("leads with the full label the cell may cut, then the hint, on focus", async () => {
    renderWithProviders(
      <CatchUpCell reading={{ kind: "queued", place: PLACE }} label="CTEM loop: queued 260/294" hint="Asked in about 2 passes." />,
    );
    screen.getByTestId("ctem-case-waits-on-queued").focus();
    const tips = await screen.findAllByTestId("ctem-case-waits-on-tip");
    expect(tips[0]).toHaveTextContent("CTEM loop: queued 260/294Asked in about 2 passes.");
  });
});

describe("the cases list's Waits on cell", () => {
  it("draws the server's reading of every open case, and '-' on a closed one alone (#7226)", async () => {
    get.mockResolvedValue({
      vertical: "cyber",
      counts: { new: 3, waiting_decision: 1 },
      cases: [
        row({ id: "c1", title: "Queued case", catch_up: PLACE, waits_on: { kind: "queued", facet: "agent", at: null } }),
        row({ id: "c2", title: "Spent case", catch_up_spent: true, waits_on: { kind: "spent", facet: "nobody", at: null } }),
        row({ id: "c3", title: "Plain case", waits_on: { kind: "none", facet: "nobody", at: null } }),
        row({ id: "c4", title: "Decision case", state: "remediating", waits_on: { kind: "decision", facet: "person", at: null, by: null, gate: null } }),
      ],
      details_unavailable: [],
    });
    renderWithProviders(<MemoryRouter><CtemCases /></MemoryRouter>);
    const queued = await screen.findByTestId("ctem-case-waits-on-queued");
    expect(queued).toHaveTextContent("CTEM loop: queued 260/294");
    expect(screen.getByTestId("ctem-case-waits-on-spent")).toHaveTextContent("Not queued: asks spent");
    const plain = screen.getByText("Plain case").closest("tr")!;
    expect(within(plain).getByTestId("ctem-case-waits-on")).toHaveTextContent("No next check");
    expect(within(plain).getByTestId("ctem-case-waits-on")).toHaveClass("text-feedback-warning-primary");
    const decision = screen.getByText("Decision case").closest("tr")!;
    expect(within(decision).getByText("A decision")).toBeInTheDocument();
  });
});
