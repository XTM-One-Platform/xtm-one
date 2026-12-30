// The detail of a Platform Health finding says when its last failure was seen (#6611): a restored finding
// shows the evidence of that read, days old at times, and must never pass for a current one.

import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { HealthFinding } from "@/types";

import { DismissDialog, FindingDetail } from "./HealthOverviewTab";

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

  it("keeps the general advice when the evidence names no server, as on a finding stored before #7380", () => {
    for (const values of [{ total: 297, offline: 184 }, { total: 297, offline: 184, servers_offline: 0, servers: [] }]) {
      const { unmount } = renderDetail({
        ...FINDING,
        check_id: "openaev.agents_offline",
        module: "openaev",
        evidence: { values, threshold: "50 % offline" },
        recommendation: "backend text",
      });
      expect(screen.getByText("Check the endpoints and the agent service: simulations cannot run on offline agents.")).toBeTruthy();
      expect(screen.queryByText(/listed below/)).toBeNull();
      unmount();
    }
  });

  it("draws the servers left out of the list compact from 1,000, the exact count on keyboard focus (#7380)", async () => {
    renderDetail({
      ...FINDING,
      check_id: "openaev.agents_offline",
      module: "openaev",
      evidence: { values: { servers_offline: 1203, servers: [{ name: "build-01", last_seen_at: "2026-11-20T12:00:00Z" }] }, threshold: 86400 },
      recommendation: "backend text",
    });
    const more = screen.getAllByRole("listitem")[1];
    expect(more.textContent).toBe("and 1.2K more");
    act(() => within(more).getByText("1.2K").focus());
    expect((await screen.findByRole("tooltip")).textContent).toBe("1,202");
  });

  it("says until when a finding is dismissed, and that its check passes when it does (#7406)", () => {
    const dismissal = { reason: "Known", by_name: "Ada", until: "2027-03-30T12:00:00Z" };
    const { unmount } = renderDetail({ ...FINDING, status: "dismissed", can_dismiss: false, dismissal });
    expect(screen.getByTestId("health-dismissed-until").textContent).toMatch(/^Dismissed until Mar 30.*clearly worse\.$/);
    unmount();
    renderDetail({ ...FINDING, status: "dismissed", can_dismiss: false, dismissal, check_passes: true });
    expect(screen.getByTestId("health-dismissed-until").textContent).toMatch(/^The check passes now\. .*until Mar 30/);
  });

  it("names no date for a finding dismissed until it resolves", () => {
    renderDetail({ ...FINDING, status: "dismissed", can_dismiss: false, dismissal: { reason: "Known", until: null } });
    expect(screen.queryByTestId("health-dismissed-until")).toBeNull();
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

describe("DismissDialog", () => {
  it("says a new outage of similar size stays hidden until the end date, and only then (#7406)", () => {
    renderWithProviders(<DismissDialog findings={[FINDING]} onClose={vi.fn()} />);
    const help = screen.getByText(/a new outage of similar size stays hidden until then/);
    expect(screen.getByRole("radiogroup").getAttribute("aria-describedby")).toBe(help.id);
    fireEvent.click(screen.getByText("Until it resolves"));
    expect(screen.queryByText(/stays hidden until then/)).toBeNull();
    expect(screen.getByText(/It ends as soon as the check passes again/)).toBeTruthy();
  });
});
