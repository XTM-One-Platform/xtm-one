// The lost runs list of Platform Health (#5738): a re-run starts an agent run, so Re-run is an AI
// affordance; when AI cannot run the rows stay listed with no Re-run and one locked footer (UX round 4 B1
// on #5825).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";

const lock = vi.hoisted(() => ({ reason: null as string | null }));
vi.mock("@/hooks/useAiLockReason", () => ({ useAiLockReason: () => lock.reason }));
vi.mock("@/components/ui/enterprise-upsell", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  AiLockedFooter: ({ reason }: { reason: string | null }) => (reason ? <div data-testid="ai-locked-footer">{reason}</div> : null),
}));
vi.mock("@/hooks/api/useHealthApi", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useRerunLostRun: () => ({ mutate: vi.fn() }),
}));

import { LostRunsList } from "./HealthOverviewTab";

const RUNS = [
  { run_id: "r-1", trigger: "event", reference: "evt-1", assignment_id: "a-1", assignment_name: "Triage" },
  { run_id: "r-2", trigger: "timer", reference: "timer-1", assignment_id: "a-2", assignment_name: "Reminders" },
];

const renderList = () =>
  renderWithProviders(
    <MemoryRouter>
      <LostRunsList runs={RUNS} />
    </MemoryRouter>,
  );

describe("LostRunsList", () => {
  beforeEach(() => {
    lock.reason = null;
  });

  it("offers Re-run on every row when AI can run, with no locked footer", () => {
    renderList();
    expect(screen.getAllByTestId("health-lost-run")).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Re-run" })).toHaveLength(2);
    expect(screen.queryByTestId("ai-locked-footer")).toBeNull();
  });

  it("lists the runs with no Re-run and one locked footer when AI is locked", () => {
    lock.reason = "ai_off";
    renderList();
    expect(screen.getAllByTestId("health-lost-run")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Re-run" })).toBeNull();
    expect(screen.getAllByTestId("ai-locked-footer")).toHaveLength(1);
  });
});
