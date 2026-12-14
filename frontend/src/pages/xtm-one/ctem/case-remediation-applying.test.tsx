// A remediation decision answered on the case page and being applied by the loop lists no option (#5434, Sam
// 14 Dec 2026): the record line names the choice and the progress, never the option cards under it.
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";

const state = vi.hoisted(() => ({ applying: false }));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true }) }));
vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItem: () => ({ data: undefined, isLoading: false, refetch: vi.fn() }),
  useWorkItems: () => ({ data: [], isLoading: false, refetch: vi.fn() }),
}));
vi.mock("./CaseGateDecision", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./CaseGateDecision")>();
  return {
    ...actual,
    useCaseGateApplying: () => {
      const shown = state.applying ? { phase: "applying" as const, label: "Add a WAF rule", runId: null } : null;
      return {
        state: shown,
        phase: shown?.phase ?? null,
        applying: state.applying,
        notice: { render: false, closing: false },
        shown,
      };
    },
    CaseGateApplyingNotice: () => null,
  };
});

const { CaseRemediationDecision } = await import("./CaseRemediationDecision");

const NOTE: CtemCaseEvent = {
  at: "2026-12-14T09:00:00Z",
  actor: "system",
  kind: "note",
  issue: null,
  from: null,
  to: null,
  reason: "Remediation options\nA. Upgrade nginx to 1.27.4: residual risk low\nB. Add a WAF rule: residual risk medium",
  evidence: null,
};

const WAITING = {
  key: "ctem.remediation.decision", phase: null, title: null, status: "waiting" as const, asked_by_agent: null, asked_of: null,
  asked_at: "2026-12-14T09:00:00Z", deadline: null, answered_at: null, answered_by: null, option: null, comment: null,
  surface: null, wait_seconds: null, decision_id: null, work_item_id: "wi-rem", decision_filed: true, next: null,
  recorded_on_case: true, reason: null, passed_at: null,
};

describe("CaseRemediationDecision being applied (#5434)", () => {
  it("lists the options while the gate waits with no decision card to answer it on", () => {
    state.applying = false;
    renderWithProviders(<CaseRemediationDecision caseId="c1" history={[NOTE]} gates={[WAITING as never]} />);
    expect(screen.getAllByTestId("ctem-case-remediation-options-card")).toHaveLength(2);
  });

  it("lists no option once answered and while the loop applies it", () => {
    state.applying = true;
    renderWithProviders(<CaseRemediationDecision caseId="c1" history={[NOTE]} gates={[WAITING as never]} />);
    expect(screen.getByTestId("ctem-case-remediation-record")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-remediation-options")).toBeNull();
    expect(screen.queryByText("Upgrade nginx to 1.27.4")).toBeNull();
  });
});
