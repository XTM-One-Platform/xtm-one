// The detail of a Platform Health finding says when its last failure was seen (#6611): a restored finding
// shows the evidence of that read, days old at times, and must never pass for a current one.

import { describe, expect, it, vi } from "vitest";
import { act, screen } from "@testing-library/react";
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

  it("draws a figure of 1,000 or more compact, the exact one on keyboard focus, and the others as they are (#7323)", async () => {
    renderDetail({ ...FINDING, check_id: "xtm_one.ctem_reader_missing", module: "xtm_one", evidence: { values: { signals: 1021, rate: 0.042 } } });
    expect(screen.queryByText("1021")).toBeNull();
    expect(screen.getByText("0.042")).toBeTruthy();
    act(() => screen.getByText("1K").focus());
    expect((await screen.findByRole("tooltip")).textContent).toBe("1,021");
  });

  it("names each offline server with the date it was last seen, and the delay as a duration (#7380)", () => {
    renderDetail({
      ...FINDING,
      check_id: "openaev.agents_offline",
      module: "openaev",
      evidence: {
        values: {
          total: 40,
          offline: 9,
          servers_offline: 5,
          servers: [
            { name: "build-01", last_seen_at: "2026-11-20T12:00:00Z" },
            { name: "build-02", last_seen_at: "2026-11-21T12:00:00Z" },
          ],
          tenant_known: false,
        },
        threshold: 86400,
      },
      recommendation: "backend text",
    });
    const servers = screen.getAllByRole("listitem").map((item) => item.textContent);
    expect(servers[0]).toMatch(/^build-01, last seen Nov 20/);
    expect(servers[1]).toMatch(/^build-02, last seen Nov 21/);
    // Ten at most are named: the rest is said, and the servers come before the totals.
    expect(servers[2]).toBe("and 3 more");
    const text = screen.getByTestId("health-finding-detail").textContent ?? "";
    expect(text.indexOf("build-01")).toBeLessThan(text.indexOf("Total"));
    expect(screen.getByText("24 h")).toBeTruthy();
    expect(screen.getByText(/^Start the servers listed below/)).toBeTruthy();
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
