// The detail of a Platform Health finding says when its last failure was seen (#6611): a restored finding
// shows the evidence of that read, days old at times, and must never pass for a current one.

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { HealthFinding } from "@/types";

import { FindingDetail } from "./HealthOverviewTab";

const FINDING: HealthFinding = {
  id: "f-1",
  check_id: "opencti.connector_stale",
  module: "opencti",
  category: "availability",
  severity: "warning",
  status: "open",
  subject: { registration_id: "r-1", connector_id: "c-1" },
  subject_name: null,
  evidence: { values: { name: "Feed" }, threshold: "30 minutes" },
  recommendation: "",
  doc_link: "",
  first_seen: "2026-11-20T12:00:00Z",
  last_seen: "2026-11-24T12:00:00Z",
  resolved_at: null,
  dismissal: null,
  can_dismiss: true,
};

const renderDetail = (finding: HealthFinding) =>
  renderWithProviders(
    <MemoryRouter>
      <FindingDetail finding={finding} onDismiss={vi.fn()} onRestore={vi.fn()} restoring={false} />
    </MemoryRouter>,
  );

describe("FindingDetail", () => {
  it("dates the evidence by the last failure seen", () => {
    renderDetail(FINDING);
    expect(screen.getByTestId("health-evidence-date").textContent).toMatch(/^Last failure seen: Nov 24.*\d/);
    expect(screen.getByText("Feed")).toBeTruthy();
  });

  it("dates an agentic finding, whose evidence has no value to list", () => {
    renderDetail({
      ...FINDING,
      check_id: "opencti.agentic.data_volume_growth",
      agentic: true,
      evidence: { source: "module_checker", read_at: "2026-11-24T12:00:00Z", checks: [] },
    });
    expect(screen.getByTestId("health-evidence-date").textContent).toMatch(/^Last failure seen: Nov 24.*\d/);
  });
});
