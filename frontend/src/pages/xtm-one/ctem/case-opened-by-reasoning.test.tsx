// SPDX-License-Identifier: Apache-2.0
// "Opened by" gate reasoning in plain words (#4954 point 5): behind the decision
// sentence, a folded "Show how the gate decided" opens the inputs the scope gate
// recorded (confidence, criticality against the threshold, primary assets reached),
// drawn from the stored decision record, display only.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import type { CtemSignal } from "@/hooks/api/useCtemSignalsApi";

vi.mock("./loop/SignalLoopTrace", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./loop/SignalLoopTrace")>()),
  SignalTraceBody: ({ id }: { id: string }) => <p data-testid="trace-body">{id}</p>,
}));

const decision = {
  reason_code: "in_scope",
  outcome: "case_opened",
  reason_params: { criticality: "high", threshold: "high", confidence: "low" },
  reconcile: { confidence: "low", assets: ["web-01"] },
  scope: { criticality: "high", threshold: "high" },
};

function signal(over: Partial<CtemSignal> = {}): CtemSignal {
  return {
    id: "sig-1",
    trigger_path: "vuln_on_running_version",
    trigger_path_label: "New vulnerability on a running version",
    lens: "world",
    source: { provider: "opencti", external_id: "x-1" },
    subject: { kind: "cve", ref: "CVE-2026-10001", label: "CVE-2026-10001" },
    observed_at: "2026-11-02T10:00:00Z",
    first_seen_at: "2026-11-02T10:00:00Z",
    last_seen_at: "2026-11-02T10:00:00Z",
    seen_count: 1,
    evidence: {},
    state: "case_opened",
    decision,
    case_id: "c1",
    recorded_via: "listener",
    ...over,
  } as CtemSignal;
}

let current: CtemSignal[] = [];
vi.mock("@/hooks/api/useCtemSignalsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemSignalsApi")>()),
  useCtemCaseSignals: () => ({ data: { total: current.length, counts: {}, signals: current }, isLoading: false, isError: false }),
}));

const { CaseOpenedBy } = await import("./CaseOpenedBy");

describe("CaseOpenedBy gate reasoning (#4954 point 5)", () => {
  it("folds the gate's inputs behind the decision sentence and opens them in words", () => {
    current = [signal()];
    renderWithProviders(<MemoryRouter><CaseOpenedBy caseId="c1" /></MemoryRouter>);
    const toggle = screen.getByTestId("ctem-case-opened-by-reasoning-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("ctem-case-opened-by-reasoning")).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const reasoning = screen.getByTestId("ctem-case-opened-by-reasoning");
    expect(within(reasoning).getByText("Confidence")).toBeInTheDocument();
    expect(within(reasoning).getByText("Matched assets")).toBeInTheDocument();
    expect(within(reasoning).getByText("web-01")).toBeInTheDocument();
  });

  it("draws no toggle when the decision record holds no input", () => {
    current = [signal({ decision: null })];
    renderWithProviders(<MemoryRouter><CaseOpenedBy caseId="c1" /></MemoryRouter>);
    expect(screen.queryByTestId("ctem-case-opened-by-reasoning-toggle")).toBeNull();
  });
});
