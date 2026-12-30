// SPDX-License-Identifier: Apache-2.0

import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseAttentionNow } from "./CaseAttentionNow";
import { CaseLoopLine } from "./case-loop";
import { caseWhyFacts, caseWhyLineFacts, caseWhyNowReasons, caseWhyTiles, caseWhyType } from "./case-why";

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
      expect(screen.queryByText("Assign CTEM owner")).toBeNull();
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

  it("says why a threat case is open: the threat in the line, its relevance over the bar and the exposure verdict in tiles; no KEV or CVSS tile", () => {
    render(THREAT);
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("UNC4899");
    expect(screen.getByTestId("ctem-case-why-tile-relevance").textContent).toContain("57 / 50");
    // The tile's value never repeats its label (UX r4 B1); the exact text is checked in ja below (en renders message ids).
    expect(screen.getByTestId("ctem-case-why-tile-exposure").textContent).toContain("Not proven");
    expect(screen.getByTestId("ctem-case-why-tile-exposure").textContent).not.toContain("Exposure not proven");
    expect(screen.queryByTestId("ctem-case-why-tile-kev")).toBeNull();
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).toBeNull();
    // 0 assets is no fact: no tile, never "-".
    expect(screen.queryByTestId("ctem-case-why-tile-assets")).toBeNull();
    expect(screen.getByTestId("ctem-case-attention-now").textContent).not.toContain("Not scored");
    expect(screen.getByTestId("ctem-case-attention-now").getAttribute("data-case-type")).toBe("threat");
  });

  it("says why a vulnerability case is open: the CVEs in the line, KEV, CVSS with its version and assets in tiles", () => {
    render(kase({}));
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("CVE-2026-1234");
    expect(screen.getByTestId("ctem-case-why-tile-kev").textContent).toContain("1");
    expect(screen.getByTestId("ctem-case-why-tile-cvss").textContent).toContain("9.8 (v3)");
    expect(screen.getByTestId("ctem-case-why-tile-assets").textContent).toContain("12");
    expect(screen.getByTestId("ctem-case-why-tile-primary_assets").textContent).toContain("2");
    expect(screen.queryByTestId("ctem-case-why-tile-relevance")).toBeNull();
  });

  it("draws no CVSS tile for a vulnerability with no score, no KEV tile at 0", () => {
    render(kase({ max_cvss: null, max_cvss_version: null, kev_count: 0, issues: [{ source: "opencti", external_id: "v1", open: true, cve: "CVE-2026-1", cvss: null }] }));
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).toBeNull();
    expect(screen.queryByTestId("ctem-case-why-tile-kev")).toBeNull();
    expect(screen.getByTestId("ctem-case-why-tile-assets")).toBeTruthy();
  });

  it("says why a misconfiguration case is open: the control in the line, its assets in a tile, never the severity the priority chip shows", () => {
    render(MISCONFIG);
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("Control or evidence decay: Entra ID conditional access");
    expect(screen.getByTestId("ctem-case-why-tile-assets").textContent).toContain("4");
    expect(screen.queryByTestId("ctem-case-why-tile-severity")).toBeNull();
    expect(screen.getByTestId("ctem-case-attention-now").textContent).not.toContain("P2");
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).toBeNull();
  });

  it("says why a misconfiguration case with no product label is open: its trigger path and the control its signal names (UX r5 B1)", () => {
    const noLabel = kase({
      ...MISCONFIG,
      product_label: null,
      issues: [
        { source: "signal", external_id: "s1", open: true, name: "Conditional access policy CA-07", trigger_path: "control_decay" },
      ] as CtemCaseDetail["issues"],
    });
    expect(caseWhyFacts(noLabel).facts.map((f) => f.key)).toEqual(["path", "subject", "assets"]);
    render(noLabel);
    expect(screen.getByTestId("ctem-case-attention-title")).toBeTruthy();
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("Control or evidence decay: Conditional access policy CA-07");
  });

  it("names the trigger path alone when the signal repeats the case title, and translates it (UX r5 B1)", () => {
    const sameAsTitle = kase({
      ...MISCONFIG,
      product_label: null,
      issues: [{ source: "signal", external_id: "s1", open: true, name: "MFA disabled on admin accounts" }] as CtemCaseDetail["issues"],
    });
    expect(caseWhyFacts(sameAsTitle).facts.map((f) => f.key)).toEqual(["path", "assets"]);
    renderWithProviders(
      <MemoryRouter>
        <CaseAttentionNow c={sameAsTitle} now={NOW} onChanged={() => undefined} />
      </MemoryRouter>,
      { locale: "fr" },
    );
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("Dégradation d'un contrôle ou de sa preuve");
  });

  it("always says why now, even with no subject: the fallback of the case type under the title (#5284)", () => {
    rights.decide = false;
    try {
      render(kase({ signal_types: [], remediation_kind: "other", kev_count: 0, max_cvss: null, issues: [], asset_count: 3, primary_asset_count: 0 }));
      expect(screen.getByTestId("ctem-case-why-tiles")).toBeTruthy();
      expect(screen.getByTestId("ctem-case-attention-title")).toBeTruthy();
      expect(screen.queryByTestId("ctem-case-attention-why")).toBeNull();
      expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe("A new exposure signal: the loop checks whether it matters to us.");
    } finally {
      rights.decide = true;
    }
  });

  it("draws the tiles in the viewer's language: localized CVSS and the product's terms in fr, the locale's list separator in ja (UX r4 B2)", () => {
    const twoCves = kase({
      issues: [
        { source: "opencti", external_id: "v1", open: true, cve: "CVE-2024-1" },
        { source: "opencti", external_id: "v2", open: true, cve: "CVE-2024-2" },
      ] as CtemCaseDetail["issues"],
    });
    const fr = renderWithProviders(
      <MemoryRouter>
        <CaseAttentionNow c={twoCves} now={NOW} onChanged={() => undefined} />
      </MemoryRouter>,
      { locale: "fr" },
    );
    expect(screen.getByTestId("ctem-case-why-tile-cvss").textContent).toContain("9,8");
    expect(screen.getByTestId("ctem-case-why-tile-assets").textContent).toContain("Actifs");
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("CVE-2024-1 et CVE-2024-2");
    fr.unmount();
    renderWithProviders(
      <MemoryRouter>
        <CaseAttentionNow c={THREAT} now={NOW} onChanged={() => undefined} />
      </MemoryRouter>,
      { locale: "ja" },
    );
    expect(screen.getByTestId("ctem-case-why-tile-exposure").textContent).toBe("露出未確認");
    renderWithProviders(
      <MemoryRouter>
        <CaseAttentionNow c={twoCves} now={NOW} onChanged={() => undefined} />
      </MemoryRouter>,
      { locale: "ja" },
    );
    const whys = screen.getAllByTestId("ctem-case-attention-why");
    const ja = whys[whys.length - 1]?.textContent ?? "";
    expect(ja).not.toContain(", ");
    expect(ja).toContain("CVE-2024-1");
  });

  it("joins 3 or more CVEs as one list with one conjunction in en, fr and es (UX r6 B1)", () => {
    const threeCves = kase({
      issues: [
        { source: "opencti", external_id: "v1", open: true, cve: "CVE-2024-21762" },
        { source: "opencti", external_id: "v2", open: true, cve: "CVE-2024-23113" },
        { source: "opencti", external_id: "v3", open: true, cve: "CVE-2024-3400" },
      ] as CtemCaseDetail["issues"],
    });
    const conjunction = { en: / and /g, fr: / et /g, es: / y /g } as const;
    for (const locale of ["en", "fr", "es"] as const) {
      const view = renderWithProviders(
        <MemoryRouter>
          <CaseAttentionNow c={threeCves} now={NOW} onChanged={() => undefined} />
        </MemoryRouter>,
        { locale },
      );
      const why = screen.getByTestId("ctem-case-attention-why").textContent ?? "";
      expect(why).toContain("CVE-2024-21762");
      expect(why.match(conjunction[locale])?.length ?? 0).toBeLessThanOrEqual(1);
      view.unmount();
    }
  });

  it("says each fact once: no fact key both in the why line and in the tiles (UX r4 B1)", () => {
    for (const c of [THREAT, MISCONFIG, kase({}), kase({ issues: [{ source: "opencti", external_id: "v1", open: true, cve: "CVE-1" }, { source: "opencti", external_id: "v2", open: true, cve: "CVE-2" }, { source: "opencti", external_id: "v3", open: true, cve: "CVE-3" }] as CtemCaseDetail["issues"] })]) {
      const { facts } = caseWhyFacts(c);
      const line = new Set(caseWhyLineFacts(facts).map((f) => f.key));
      const tiles = caseWhyTiles(facts).map((f) => f.key);
      expect(tiles.filter((key) => line.has(key))).toEqual([]);
      expect(line.size + tiles.length).toBe(facts.length);
    }
  });

  it("draws no tile row when no fact has a value, no subject line when nothing is known, and still a why now", () => {
    render(kase({ signal_types: [], remediation_kind: "other", kev_count: 0, max_cvss: null, issues: [], asset_count: 0, primary_asset_count: 0 }));
    expect(screen.queryByTestId("ctem-case-why-tiles")).toBeNull();
    expect(screen.queryByTestId("ctem-case-attention-why")).toBeNull();
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).not.toBe("");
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

  // #6869: the date of the lists, and what it is.
  it("says whether the due date is the SLA or a chosen date, with the SLA beside a chosen one", () => {
    const sla = "2026-11-24T11:00:00Z";
    const { unmount } = render(kase({ due_at: sla, sla_due_at: sla, due_source: "sla" }));
    expect(screen.getByTestId("ctem-case-due").textContent).toContain("Due date (SLA)");
    expect(screen.queryByTestId("ctem-case-due-sla")).toBeNull();
    unmount();
    render(kase({ due_at: "2026-12-25T11:00:00Z", sla_due_at: sla, due_source: "chosen" }));
    expect(screen.getByTestId("ctem-case-due").textContent).toContain("Due date (chosen)");
    expect(screen.getByTestId("ctem-case-due-sla").textContent).toContain("SLA");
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

describe("CaseAttentionNow: why now, by case type, never an id (#5284)", () => {
  it("a vulnerability: exploited in the wild (KEV), on primary assets", () => {
    expect(caseWhyNowReasons(kase({}), NOW)).toEqual(["exploited", "primary_assets"]);
    render(kase({}));
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe(
      "Why now: exploited in the wild (why now) and it reaches primary assets (why now).",
    );
  });

  it("a vulnerability with no KEV: likely exploited from EPSS, SLA past", () => {
    const c = kase({ kev_count: 0, max_epss: 0.42, primary_asset_count: 0, sla_due_at: "2026-11-20T12:00:00Z" });
    expect(caseWhyNowReasons(c, NOW)).toEqual(["likely_exploited", "sla_breached"]);
  });

  it("null aggregates: KEV and EPSS are read from the visible open issues (UX R2 B1)", () => {
    const c = kase({
      kev_count: null,
      max_epss: null,
      primary_asset_count: 0,
      issues: [
        { source: "opencti", external_id: "v1", open: true, cve: "CVE-2017-0144", cvss: 8.1, kev: true, epss: 0.94 },
        { source: "opencti", external_id: "v2", open: false, cve: "CVE-2017-0145", cvss: 8.1, kev: true },
      ],
    });
    expect(caseWhyNowReasons(c, NOW)).toEqual(["exploited"]);
    const tiles = caseWhyFacts(c).facts;
    expect(tiles.find((f) => f.key === "kev")?.value).toBe(1);
    expect(tiles.find((f) => f.key === "epss")?.value).toBe(0.94);
    const likely = kase({ kev_count: null, max_epss: null, primary_asset_count: 0, issues: [{ source: "opencti", external_id: "v1", open: true, cve: "CVE-1", epss: 0.3 }] });
    expect(caseWhyNowReasons(likely, NOW)).toEqual(["likely_exploited"]);
    const restricted = kase({ kev_count: null, max_epss: null, primary_asset_count: 0, aggregates_restricted: true, issues: [{ source: "opencti", external_id: "v1", open: true, kev: true }] });
    expect(caseWhyNowReasons(restricted, NOW)).toEqual([]);
  });

  it("counts a CVE once however many devices carry it, and an exploited issue with no CVE for one (#6693)", () => {
    const issue = (id: string, cve: string | null) => ({ source: "opencti", external_id: id, open: true, cve, kev: true });
    const twoCves = [issue("v1", "CVE-2026-1"), issue("v2", "CVE-2026-1"), issue("v3", "CVE-2026-2"), issue("v4", "CVE-2026-2")];
    const kev = (over: Parameters<typeof kase>[0]) => caseWhyFacts(kase({ primary_asset_count: 0, ...over })).facts.find((f) => f.key === "kev")?.value;
    for (const kev_count of [2, 0, null]) {
      expect(kev({ kev_count, issues: twoCves })).toBe(2);
      expect(caseWhyNowReasons(kase({ kev_count, primary_asset_count: 0, issues: twoCves }), NOW)).toContain("exploited");
    }
    expect(kev({ kev_count: 5, issues: twoCves })).toBe(5);
    // A signal names its exploited CVEs in `kev_cves`; its `cve` is only the first it names.
    const signals = [
      { ...issue("s1", "CVE-2026-8"), kev_cves: ["CVE-2026-1", "CVE-2026-2"] },
      { ...issue("s2", "CVE-2026-9"), kev_cves: ["CVE-2026-2"] },
    ];
    expect(kev({ kev_count: null, issues: signals })).toBe(2);
    expect(kev({ kev_count: null, issues: [issue("v1", null), issue("v2", null)] })).toBe(1);
    expect(kev({ kev_count: null, aggregates_restricted: true, issues: twoCves })).toBeUndefined();
  });

  it("a threat: relevant above the bar, exposure proven, SLA close", () => {
    const c = kase({ ...THREAT, scoping: { verdict: "proven affected", score: 57, bar: 50, at: "2026-11-21T12:00:00Z" }, sla_due_at: "2026-11-23T12:00:00Z" });
    expect(caseWhyNowReasons(c, NOW)).toEqual(["exposure_proven", "relevant", "sla_soon"]);
  });

  it("a closed case has no SLA reason; an open one still does (#6263)", () => {
    const due = { kev_count: 0, primary_asset_count: 0, sla_due_at: "2026-11-23T12:00:00Z" };
    for (const state of ["resolved", "accepted_risk", "mitigated_watching"] as const) {
      expect(caseWhyNowReasons(kase({ ...due, state }), NOW)).toEqual([]);
      expect(caseWhyNowReasons(kase({ ...due, state, sla_due_at: "2026-11-20T12:00:00Z" }), NOW)).toEqual([]);
    }
    expect(caseWhyNowReasons(kase({ ...due, state: "analyzing" }), NOW)).toEqual(["sla_soon"]);
  });

  it("an indicative SLA is never a reason", () => {
    const c = kase({ kev_count: 0, primary_asset_count: 0, sla_due_at: "2026-11-20T12:00:00Z", sla_provisional: true });
    expect(caseWhyNowReasons(c, NOW)).toEqual([]);
  });

  it("a misconfiguration with no reason yet: the fallback of its type, never empty", () => {
    render(kase({ ...MISCONFIG, primary_asset_count: 0 }));
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe("A security control drifted on our assets: the loop checks the impact.");
  });

  it.each([
    ["internet_facing_asset", "A new internet-facing asset appeared: the loop checks what is reachable on it."],
    ["public_address_asset", "A new asset with a public address appeared: the loop checks whether it is exposed."],
    ["unknown_asset", "An asset that only runZero knows was found: the loop checks what it is."],
    ["new_host", "A new host appeared on our attack surface: the loop checks whether it is exposed."],
    ["new_port", "A new port was reported on our attack surface: the loop checks whether it is exposed."],
    ["tls_change", "The encryption of a service on our attack surface changed: the loop checks the impact."],
    [null, "Something changed on our attack surface: the loop checks whether it exposes us."],
  ] as const)("an attack-surface change (%s) never says a control drifted, nor intelligence alone (#6700)", (surface_change, sentence) => {
    const signal = { source: "signal", external_id: "s-1", open: true, name: "app.example.com", surface_change };
    for (const asset_count of [0, 1]) {
      const c = kase({
        ...MISCONFIG,
        remediation_kind: "close_exposure",
        signal_types: ["surface_drift"],
        primary_asset_count: 0,
        asset_count,
        validations: [],
        scoping: null,
        issues: [signal] as unknown as CtemCaseDetail["issues"],
      });
      const { unmount } = render(c);
      expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe(sentence);
      unmount();
    }
  });

  it.each([
    ["new_exposure", "A new exposure was reported on our assets: the loop checks the impact."],
    ["blind_spot", "Some of our assets are not fully visible to our tools: the loop checks what is missing."],
    ["credential_leak", "A leaked credential was reported: the loop checks the impact."],
    ["stale_asset", "An asset may no longer be in use: the loop checks what to do with it."],
    ["mitigation_regression", "A security control drifted on our assets: the loop checks the impact."],
  ])("a case opened on %s says so (#6700)", (path, sentence) => {
    render(kase({ ...MISCONFIG, signal_types: [path], primary_asset_count: 0 }));
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe(sentence);
  });

  it("a threat package named with an internal lead and a case id reads as the threat alone", () => {
    const c = kase({
      ...THREAT,
      threat_package: { restricted: false, coverage_requested: false, name: "CTEM threat package - APT28 against Filigran (case d5180942-4edf-4ae6-b992-552c967342e8)", at: null },
    });
    render(c);
    const why = screen.getByTestId("ctem-case-attention-why").textContent ?? "";
    expect(why).toBe("APT28 against Filigran");
    expect(screen.getByTestId("ctem-case-attention-now").textContent).not.toMatch(/[0-9a-f]{8}-[0-9a-f]{4}/);
  });

  it("a threat with only a failed validation: N techniques ran undetected, no tile, never the fallback (scope addition 4)", () => {
    const c = kase({
      ...THREAT,
      scoping: null,
      validations: [{ provider: "openaev", kind: "simulation", ref: "9b5d7c67", result: "failed", conclusive: true, evidence_type: "validation", at: "2026-11-21T12:00:00Z" }],
      detection_gaps_open: 4,
    });
    expect(caseWhyNowReasons(c, NOW)).toEqual(["not_detected"]);
    render(c);
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe(
      "Why now: 4 attack techniques ran undetected in a simulation (why now).",
    );
    expect(screen.queryByTestId("ctem-case-why-tiles")).toBeNull();
  });

  it("a failed simulation with no detection gap reads not stopped; a failed version read proves the exposure (scope addition 4)", () => {
    const simulated = kase({
      ...THREAT,
      scoping: null,
      validations: [{ provider: "openaev", kind: "simulation", ref: "s1", result: "failed", at: "2026-11-21T12:00:00Z" }],
    });
    expect(caseWhyNowReasons(simulated, NOW)).toEqual(["not_stopped"]);
    // A person's answer on the case page is no simulation (UX round 1 on #7374, B5).
    const said = kase({
      ...THREAT,
      scoping: null,
      validations: [{ provider: "manual", kind: "manual", ref: "SEC-1", result: "failed", evidence_type: "validation", at: "2026-11-21T12:00:00Z" }],
    });
    expect(caseWhyNowReasons(said, NOW)).toEqual(["still_exposed"]);
    const read = kase({
      kev_count: 0,
      primary_asset_count: 0,
      validations: [
        {
          provider: "defender",
          kind: "version",
          ref: "r1",
          result: "failed",
          conclusive: true,
          evidence_type: "exposure",
          source_mode: "active",
          running_versions: [{ asset: "srv-01", product: "OpenSSH", version: "9.1" }],
          at: "2026-11-21T12:00:00Z",
        },
      ],
    });
    expect(caseWhyNowReasons(read, NOW)).toEqual(["exposure_read"]);
    // #6581: no version read, so the sentence names the active check, or a check alone when its mode is not active.
    const scan = (source_mode?: string) =>
      kase({
        kev_count: 0,
        primary_asset_count: 0,
        validations: [{ provider: "openaev", kind: "rescan", ref: "r3", result: "failed", conclusive: true, evidence_type: "exposure", source_mode, at: "2026-11-21T12:00:00Z" }],
      });
    expect(caseWhyNowReasons(scan("active"), NOW)).toEqual(["exposure_active"]);
    expect(caseWhyNowReasons(scan("passive"), NOW)).toEqual(["exposure_checked"]);
    expect(caseWhyNowReasons(scan(), NOW)).toEqual(["exposure_checked"]);
    expect(caseWhyNowReasons({ ...scan("active"), scoping: { verdict: "proven affected", score: null, bar: null, at: "2026-11-21T12:00:00Z" } }, NOW)).toEqual(["exposure_proven"]);
    const inconclusive = kase({
      kev_count: 0,
      primary_asset_count: 0,
      validations: [{ provider: "defender", kind: "version", ref: "r2", result: "failed", conclusive: false, evidence_type: "exposure", at: "2026-11-21T12:00:00Z" }],
    });
    expect(caseWhyNowReasons(inconclusive, NOW)).toEqual([]);
  });

  it("a threat with no reason, no asset matched and no score says so in one honest line (scope addition 4)", () => {
    const c = kase({ ...THREAT, scoping: null, validations: [] });
    expect(caseWhyNowReasons(c, NOW)).toEqual([]);
    render(c);
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).toBe(
      "Nothing matched on our assets yet and its relevance is not scored: opened on intelligence alone, the loop is still checking.",
    );
  });

  it("a product label led by an id prefix reads without it", () => {
    const c = kase({ title: "Patch CVE-2026-124194", product_label: "CTEM e68b82dc: classic Outlook NTLM hash leak", issues: [] });
    render(c);
    expect(screen.getByTestId("ctem-case-attention-why").textContent).toBe("classic Outlook NTLM hash leak");
  });
});
