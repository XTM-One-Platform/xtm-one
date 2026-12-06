// The post-quantum compliance card of Governance & Risk (#3975): the
// requirements as the backend judged them, the deadline line, the open cases,
// the empty state before any TLS read, and the evidence export.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { PqcCompliance, PqcComplianceRequirement } from "@/hooks/api/useCtemCasesApi";
import { PqcComplianceCard } from "./PqcComplianceCard";
import { pqcDeadlineLine, pqcNothingRead } from "./pqc-compliance";

function requirement(over: Partial<PqcComplianceRequirement>): PqcComplianceRequirement {
  return {
    key: "chrome-ecdsa-p256-ca",
    authority: "Google Chrome root program",
    title: "No ECDSA P-256 certificate authority in a presented chain",
    deadline: "2027-03-15",
    covers: ["ca_p256"],
    reference: "https://www.chromium.org/Home/chromium-security/root-ca-policy/",
    status: "at_risk",
    days_left: 99,
    open_endpoints: 3,
    accepted_endpoints: 0,
    cleared_endpoints: 0,
    groups: [{ group: "Web front", endpoints: 3, case_id: "c-1", case_state: "triage", open: true }],
    case_ids: ["c-1"],
    partial: false,
    ...over,
  };
}

const state = vi.hoisted(() => ({
  data: undefined as PqcCompliance | undefined,
  isError: false,
  mutate: vi.fn(),
}));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useCtemPqcCompliance: () => ({ data: state.data, isError: state.isError }),
  useExportPqcComplianceEvidence: () => ({ isPending: false, mutate: state.mutate }),
}));

function view(requirements: PqcComplianceRequirement[]): PqcCompliance {
  return {
    as_of: "2026-12-06T00:00:00Z",
    at_risk_days: 365,
    requirements,
    counts: { overdue: 0, at_risk: 0, migrating: 0, ready: 0, no_data: 0 },
    groups: { total: 1, open: 1, endpoints: 3, unknown: 0 },
    measured: {},
  };
}

function card() {
  return renderWithProviders(
    <MemoryRouter>
      <PqcComplianceCard />
    </MemoryRouter>,
  );
}

describe("PqcComplianceCard", () => {
  it("lists each requirement with its status, deadline line, open endpoints and the case behind it", () => {
    state.data = view([requirement({}), requirement({ key: "cnsa-2-0-web-cloud", status: "ready", open_endpoints: 0, groups: [] })]);
    card();
    expect(screen.getByTestId("ctem-pqc-status-chrome-ecdsa-p256-ca").textContent).toBe("At risk");
    expect(screen.getByTestId("ctem-pqc-deadline-chrome-ecdsa-p256-ca").textContent).toContain("99 days left");
    expect(screen.getByTestId("ctem-pqc-cases-chrome-ecdsa-p256-ca").textContent).toContain("Web front");
    expect(screen.getByRole("link", { name: /No ECDSA P-256/ }).getAttribute("href")).toBe("/ctem/cases/c-1");
    expect(screen.getByTestId("ctem-pqc-status-cnsa-2-0-web-cloud").textContent).toBe("Ready");
    expect(screen.getAllByTestId("ctem-pqc-requirement-row")[1].textContent).toContain("None open");
  });

  it("says nothing was read yet, without an export, before the first TLS read", () => {
    state.data = view([requirement({ status: "no_data", open_endpoints: 0, groups: [] })]);
    card();
    expect(screen.getByTestId("ctem-pqc-compliance-empty")).toBeTruthy();
    expect(screen.queryByTestId("ctem-pqc-compliance-export")).toBeNull();
  });

  it("exports the evidence from the card header", () => {
    state.data = view([requirement({})]);
    card();
    fireEvent.click(screen.getByTestId("ctem-pqc-compliance-export"));
    expect(state.mutate).toHaveBeenCalledTimes(1);
  });

  it("states a read the server refused", () => {
    state.data = undefined;
    state.isError = true;
    card();
    expect(screen.getByTestId("ctem-pqc-compliance-error")).toBeTruthy();
    state.isError = false;
  });
});

describe("pqc-compliance helpers", () => {
  const t = (id: string, values?: Record<string, string | number>) =>
    id.includes("past the deadline")
      ? `${values?.count} past`
      : values?.count === 0
        ? "Due today"
        : `${values?.count} left`;

  it("words the deadline before, on and after the day", () => {
    expect(pqcDeadlineLine(10, t)).toBe("10 left");
    expect(pqcDeadlineLine(0, t)).toBe("Due today");
    expect(pqcDeadlineLine(-4, t)).toBe("4 past");
  });

  it("finds the view with nothing read", () => {
    const rows = [requirement({ status: "overdue" }), requirement({ status: "migrating" })];
    expect(pqcNothingRead([requirement({ status: "no_data" })])).toBe(true);
    expect(pqcNothingRead(rows)).toBe(false);
    expect(pqcNothingRead([])).toBe(false);
  });
});
