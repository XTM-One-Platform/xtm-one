// SPDX-License-Identifier: Apache-2.0

import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseAttentionNow } from "./CaseAttentionNow";
import { CaseLoopLine } from "./case-loop";
import { caseWhyType } from "./case-why";

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useMe: () => ({ data: { id: "u1" } }),
  useUserDirectory: () => ({ data: [] }),
}));

const rights = vi.hoisted(() => ({ decide: true, configure: false }));
vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => rights }));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useBulkUpdateCtemCases: () => ({ isPending: false, mutate: () => undefined, mutateAsync: () => Promise.resolve({ updated: [], failed: [] }) }),
  useMergeCtemCases: () => ({ isPending: false, mutate: () => undefined }),
}));

const NOW = Date.parse("2026-11-22T12:00:00Z");

const render = (c: CtemCaseDetail) =>
  renderWithProviders(
    <MemoryRouter>
      <CaseAttentionNow c={c} now={NOW} onChanged={() => undefined} />
    </MemoryRouter>,
  );

function kase(over: Partial<CtemCaseDetail>): CtemCaseDetail {
  return {
    id: "c-1",
    title: "Upgrade nginx",
    remediation_kind: "upgrade",
    priority: "critical",
    state: "new",
    open_issue_count: 3,
    restricted_count: 0,
    primary_asset_count: 2,
    kev_count: 1,
    max_cvss: 9.8,
    max_cvss_version: "3",
    max_epss: null,
    asset_count: 12,
    owner_user_id: null,
    due_at: null,
    created_at: "2026-11-19T12:00:00Z",
    updated_at: "2026-11-21T12:00:00Z",
    state_since: "2026-11-21T12:00:00Z",
    signal_types: ["new_vulnerability"],
    keys: [],
    issues: [{ source: "opencti", external_id: "v1", open: true, cve: "CVE-2026-1234", cvss: 9.8 }],
    history: [],
    ...over,
  } as CtemCaseDetail;
}

describe("CaseAttentionNow for a CTEM viewer (#5130)", () => {
  it("says why the case needs attention but offers no action to a person without the CTEM decide right", () => {
    rights.decide = false;
    try {
      render(kase({}));
      expect(screen.getByTestId("ctem-case-attention-why").textContent).toContain("CVE-2026-1234");
      expect(screen.queryByTestId("ctem-case-attention-next")).toBeNull();
      expect(screen.queryByTestId("ctem-cases-single-assign")).toBeNull();
      expect(screen.queryByText("Assign owner")).toBeNull();
    } finally {
      rights.decide = true;
    }
  });
});

/** A threat case like 463ffee0: no CVE facts, the relevance and the exposure verdict from the scoping note. */
const THREAT = kase({
  title: "Respond to UNC4899",
  remediation_kind: "validation",
  signal_types: ["relevant_threat"],
  kev_count: 0,
  max_cvss: null,
  max_cvss_version: null,
  asset_count: 0,
  primary_asset_count: 0,
  issues: [],
  threat_package: { restricted: false, coverage_requested: false, name: "UNC4899", at: null },
  scoping: { verdict: "unproven", score: 57, bar: 50, at: "2026-11-21T12:00:00Z" },
});

/** A misconfiguration case: a control, its severity and its assets, no CVE. */
const MISCONFIG = kase({
  title: "MFA disabled on admin accounts",
  remediation_kind: "config",
  signal_types: ["control_decay"],
  product_label: "Entra ID conditional access",
  severity: "P2",
  kev_count: 0,
  max_cvss: null,
  issues: [],
  asset_count: 4,
  primary_asset_count: 0,
});

describe("CaseAttentionNow: the why of a case by its type (#5128)", () => {
  it("reads the case type from its signals and its data, never a product name", () => {
    expect(caseWhyType(THREAT)).toBe("threat");
    expect(caseWhyType(kase({}))).toBe("vulnerability");
    expect(caseWhyType(MISCONFIG)).toBe("misconfiguration");
    expect(caseWhyType(kase({ signal_types: [], remediation_kind: "other", kev_count: 0, max_cvss: null, issues: [] }))).toBe("other");
  });

  it("says why a threat case is open: the threat, its relevance over the bar, the exposure verdict; no KEV or CVSS tile", () => {
    render(THREAT);
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("UNC4899, relevant 57 over a bar of 50, exposure not proven");
    expect(screen.getByTestId("ctem-case-why-tile-relevance").textContent).toContain("57 / 50");
    expect(screen.getByTestId("ctem-case-why-tile-exposure").textContent).toContain("Exposure not proven");
    expect(screen.queryByTestId("ctem-case-why-tile-kev")).toBeNull();
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).toBeNull();
    // 0 assets is no fact: no tile, never "-".
    expect(screen.queryByTestId("ctem-case-why-tile-assets")).toBeNull();
    expect(screen.getByTestId("ctem-case-attention-now").textContent).not.toContain("Not scored");
    expect(screen.getByTestId("ctem-case-attention-now").getAttribute("data-case-type")).toBe("threat");
  });

  it("says why a vulnerability case is open: CVE, KEV, CVSS with its version, assets", () => {
    render(kase({}));
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("CVE-2026-1234, 1 KEV, CVSS 9.8 (v3), on 12 assets, incl. 2 primary assets");
    expect(screen.getByTestId("ctem-case-why-tile-kev").textContent).toContain("1");
    expect(screen.getByTestId("ctem-case-why-tile-cvss").textContent).toContain("9.8 (v3)");
    expect(screen.getByTestId("ctem-case-why-tile-assets").textContent).toContain("12");
    expect(screen.queryByTestId("ctem-case-why-tile-relevance")).toBeNull();
  });

  it("draws no CVSS tile for a vulnerability with no score, no KEV tile at 0", () => {
    render(kase({ max_cvss: null, max_cvss_version: null, kev_count: 0, issues: [{ source: "opencti", external_id: "v1", open: true, cve: "CVE-2026-1", cvss: null }] }));
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).toBeNull();
    expect(screen.queryByTestId("ctem-case-why-tile-kev")).toBeNull();
    expect(screen.getByTestId("ctem-case-why-tile-assets")).toBeTruthy();
  });

  it("says why a misconfiguration case is open: the control, its severity, its assets", () => {
    render(MISCONFIG);
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("Entra ID conditional access, severity P2, on 4 assets");
    expect(screen.getByTestId("ctem-case-why-tile-severity").textContent).toContain("P2");
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).toBeNull();
  });

  it("draws no tile row when no fact has a value, and no why line when nothing is known", () => {
    render(kase({ signal_types: [], remediation_kind: "other", kev_count: 0, max_cvss: null, issues: [], asset_count: 0, primary_asset_count: 0 }));
    expect(screen.queryByTestId("ctem-case-why-tiles")).toBeNull();
    expect(screen.queryByTestId("ctem-case-attention-why")).toBeNull();
    expect(screen.getByTestId("ctem-case-dates")).toBeTruthy();
  });

  it("never says what the case waits for: that stays in the status chip and the Decisions card", () => {
    render(THREAT);
    expect(screen.getByTestId("ctem-case-attention-now").textContent).not.toContain("Waiting for");
  });

  it("collapses opened, age, last change and due to one secondary line", () => {
    render(kase({ due_at: "2026-11-25T11:00:00Z" }));
    const dates = screen.getByTestId("ctem-case-dates");
    expect(dates.tagName).toBe("P");
    expect(screen.getByTestId("ctem-case-created").textContent).toContain("Opened");
    expect(screen.getByTestId("ctem-case-age").textContent).toBe("3 days");
    expect(screen.getByTestId("ctem-case-last-change").textContent).toContain("Last change");
    expect(screen.getByTestId("ctem-case-due").textContent).toContain("Due date");
  });

  it("says 1 day in the singular and Today on the day it opened", () => {
    const { unmount } = render(kase({ created_at: "2026-11-21T11:00:00Z" }));
    expect(screen.getByTestId("ctem-case-age").textContent).toBe("1 day");
    unmount();
    render(kase({ created_at: "2026-11-22T08:00:00Z" }));
    expect(screen.getByTestId("ctem-case-age").textContent).toBe("Today");
  });

  it("draws no due date when the case has none", () => {
    render(kase({ due_at: null, sla_due_at: null }));
    expect(screen.queryByTestId("ctem-case-due")).toBeNull();
  });

  // #4312: an unproven case's SLA is indicative: the chip says so; the Due date is the case due date.
  it("keeps the indicative SLA in the header chip and the case due date as the Due date", () => {
    const c = kase({ due_at: "2026-11-25T11:00:00Z", sla_due_at: "2026-11-21T11:00:00Z", sla_breached_at: "2026-11-21T11:05:00Z", sla_provisional: true, severity: "P1" });
    renderWithProviders(
      <MemoryRouter>
        <CaseLoopLine c={c} now={NOW} />
        <CaseAttentionNow c={c} now={NOW} onChanged={() => undefined} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-sla-indicative").textContent).toMatch(/^Indicative SLA: /);
    expect(screen.queryByTestId("ctem-case-escalated")).toBeNull();
    const shown = screen.getByTestId("ctem-case-due").textContent;
    const { unmount } = render(kase({ due_at: "2026-11-25T11:00:00Z", sla_due_at: null }));
    const dues = screen.getAllByTestId("ctem-case-due");
    expect(dues[dues.length - 1].textContent).toBe(shown);
    unmount();
  });

  it("shows the why and the dates on a resolved case, never a next action", () => {
    render(kase({ state: "resolved" }));
    expect(screen.queryByTestId("ctem-case-attention-next")).toBeNull();
    expect(screen.getByTestId("ctem-case-created")).toBeTruthy();
  });
});
