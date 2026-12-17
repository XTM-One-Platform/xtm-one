// SPDX-License-Identifier: Apache-2.0

/**
 * The relevance panel of the case header (#5355): the Relevance tile opens it when the case carries
 * the structured record; it shows the score and bar, the qualifying rule in plain words, the factor
 * table with weights and reasons, the decisive factor, the scorer with its run link and time, and the
 * input-quality caveats from structured fields. The why now names the rule, never the tile's figures.
 */
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { CtemCaseDetail, CtemCaseRelevance } from "@/hooks/api/useCtemCasesApi";
import es from "@/i18n/lang/es.json";
import ja from "@/i18n/lang/ja.json";
import { renderWithProviders } from "@/testing/providers";
import { CaseAttentionNow } from "./CaseAttentionNow";
import { caseNothingMatched, casePirMatch, caseWhyNowReasons } from "./case-why";

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useMe: () => ({ data: { id: "u1" } }),
  useUserDirectory: () => ({ data: [] }),
}));
vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => ({ decide: false, configure: false }) }));

const NOW = Date.parse("2026-12-13T12:00:00Z");
const RUN = "7d1e9b30-0000-4000-8000-000000000002";

const RELEVANCE: CtemCaseRelevance = {
  relevant: true,
  pir_score: 75,
  pir_bar: 75,
  rule: "score_bar",
  rule_recorded: true,
  factors: [
    { name: "sector", score: 70, weight: 15, applicable: true, reason: "Targets technology companies." },
    { name: "region", score: 85, weight: 10, applicable: true, reason: "Active in France." },
    { name: "software", score: 40, weight: 30, applicable: true, reason: "One product named." },
    { name: "primary_assets", score: 60, weight: 20, applicable: true, reason: "Reaches identity systems." },
    { name: "pir", score: 75, weight: 15, applicable: true, reason: "Ransomware PIR." },
    { name: "activity", score: 70, weight: 10, applicable: true, reason: "Three campaigns." },
  ],
  weighted_sum: 61.2,
  rounding: "half_up",
  sum_matches: true,
  decisive: "software",
  scorer: { agent_id: "a1", agent_name: "Threat Relevance Analyst", run_id: RUN, at: "2026-12-13T08:58:00+00:00" },
  pir_id: "pir--1",
  pir: { id: "pir--1", name: "Ransomware", missing: ["question", "owner", "review_cadence"] },
  name_match_cves: [{ cve: "CVE-2024-1234", confidence: 50 }],
};

function threat(relevance: CtemCaseRelevance | null, score = 61, bar = 50): CtemCaseDetail {
  const over: Partial<CtemCaseDetail> = {
    id: "c-1",
    title: "Respond to a ransomware group",
    remediation_kind: "validation",
    priority: "medium",
    state: "new",
    open_issue_count: 0,
    restricted_count: 0,
    primary_asset_count: 0,
    kev_count: 0,
    max_cvss: null,
    max_cvss_version: null,
    max_epss: null,
    asset_count: 0,
    owner_user_id: null,
    due_at: null,
    created_at: "2026-12-12T12:00:00Z",
    updated_at: "2026-12-13T10:00:00Z",
    state_since: "2026-12-13T10:00:00Z",
    signal_types: ["relevant_threat"],
    keys: [],
    issues: [],
    history: [],
    threat_package: { restricted: false, coverage_requested: false, name: "Ransomware group", at: null },
    scoping: { verdict: "unproven", score, bar, at: "2026-12-13T09:00:00Z", relevance },
  };
  return over as CtemCaseDetail;
}

const render = (c: CtemCaseDetail) =>
  renderWithProviders(
    <MemoryRouter>
      <CaseAttentionNow c={c} now={NOW} onChanged={() => undefined} />
    </MemoryRouter>,
  );

describe("CaseRelevancePanel (#5355)", () => {
  it("opens from the Relevance tile with the factors, weights, rule, decisive factor and scorer (acceptance 1)", () => {
    render(threat(RELEVANCE));
    const tile = screen.getByTestId("ctem-case-why-tile-relevance");
    expect(tile.tagName).toBe("BUTTON");
    fireEvent.click(tile);
    const panel = screen.getByTestId("ctem-case-relevance-panel");
    expect(within(panel).getByTestId("ctem-case-relevance-rule").getAttribute("data-rule")).toBe("score_bar");
    const rows = within(panel).getByTestId("ctem-case-relevance-factors").querySelectorAll("tbody tr");
    expect(rows).toHaveLength(6);
    const software = within(panel).getByTestId("ctem-case-relevance-factor-software");
    expect(software.getAttribute("data-decisive")).toBe("true");
    expect(software.textContent).toContain("40");
    expect(software.textContent).toContain("One product named.");
    expect(within(panel).getByTestId("ctem-case-relevance-sum").getAttribute("data-matches")).toBe("true");
    expect(within(panel).getByTestId("ctem-case-relevance-run").getAttribute("href")).toBe(`/operations/executions/${RUN}`);
    expect(within(panel).getByTestId("ctem-case-relevance-scorer").textContent).toContain("Threat Relevance Analyst");
  });

  it("shows the input-quality caveats from structured fields (point 12)", () => {
    render(threat(RELEVANCE));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    expect(screen.getByTestId("ctem-case-relevance-caveat-cves").textContent).toContain("CVE-2024-1234");
    expect(screen.getByTestId("ctem-case-relevance-caveat-pir").textContent).toContain("Ransomware");
  });

  it("keeps every CVE id on one line in the name-match caveat (UX #5367 B1)", () => {
    const cves = [
      { cve: "CVE-2024-3400", confidence: 40 },
      { cve: "CVE-2023-4966", confidence: 55 },
      { cve: "CVE-2024-21887", confidence: 35 },
      { cve: "CVE-2023-46805", confidence: 30 },
    ];
    render(threat({ ...RELEVANCE, name_match_cves: cves }));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    const caveat = screen.getByTestId("ctem-case-relevance-caveat-cves");
    const ids = within(caveat).getAllByTestId("ctem-case-relevance-cve");
    // Each id is its own element (the nowrap span), never text split across the sentence.
    expect(ids.map((node) => node.textContent)).toEqual(cves.map((c) => c.cve));
    for (const node of ids) expect(node.tagName).toBe("SPAN");
    expect(caveat.textContent).toContain("CVE-2023-4966 (confidence 55)");
  });

  it("renders a not-applicable factor as a plain, unwrapped label in a column sized to it (UX #5367 B2)", () => {
    const factors = RELEVANCE.factors!.map((f) => (f.name === "region" ? { ...f, applicable: false, reason: "" } : f));
    render(threat({ ...RELEVANCE, factors }));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    const cell = screen.getByTestId("ctem-case-relevance-score-region");
    expect(cell.textContent).toBe("Not applicable");
    expect(cell.getAttribute("data-applicable")).toBe("false");
    const sector = screen.getByTestId("ctem-case-relevance-score-sector");
    expect(sector.textContent).toBe("70");
    expect(sector.getAttribute("data-applicable")).toBe("true");
  });

  it("never names a PIR by its raw id when its name is empty (UX #5367 B3)", () => {
    render(threat({ ...RELEVANCE, pir: { id: "pir--9f3a2c", name: "", missing: ["owner"] } }));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    const caveat = screen.getByTestId("ctem-case-relevance-caveat-pir");
    expect(caveat.textContent).not.toContain("pir--9f3a2c");
    expect(caveat.textContent).toContain("An intelligence requirement has no owner (PIR field)");
  });

  it("lists the missing PIR fields with 'or' after the negation (UX #5367 B4)", () => {
    render(threat(RELEVANCE));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    const caveat = screen.getByTestId("ctem-case-relevance-caveat-pir").textContent ?? "";
    expect(caveat).toMatch(/has no .+, .+, or .+:/);
    expect(caveat).not.toMatch(/has no [^:]* and /);
  });

  it("keeps the catalogs true to the copy: es rounding rule, ja list without spaces and a full-width colon (UX #5367 B4, B5, A3)", () => {
    const sum = "Weighted sum {sum}, rounded half up to {score}. A factor marked not applicable is left out and the others are reweighted.";
    expect((es as Record<string, string>)[sum]).not.toContain("hacia arriba a");
    const ja_ = ja as Record<string, string>;
    for (const key of [
      "The intelligence requirement {name} has no {fields}: complete it in Settings so its score can be trusted.",
      "An intelligence requirement has no {fields}: complete it in Settings so its score can be trusted.",
    ]) {
      expect(ja_[key]).not.toMatch(/ \{fields\}|\{fields\} | \{name\}|\{name\} /);
    }
    const cves = "{count, plural, one {# CVE is} other {# CVEs are}} linked to this threat by a name match alone: {cves}. Check them before acting on them.";
    expect(ja_[cves]).not.toContain(": {cves}");
  });

  it("draws no caveat section when the inputs are clean", () => {
    render(threat({ ...RELEVANCE, pir: { id: "pir--1", name: "Ransomware", missing: [] }, name_match_cves: [] }));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    expect(screen.queryByTestId("ctem-case-relevance-caveats")).toBeNull();
  });

  it("says the factors were not recorded on an older record", () => {
    render(threat({ ...RELEVANCE, factors: null, weighted_sum: null, rounding: null, sum_matches: false, decisive: null, scorer: null }));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    expect(screen.getByTestId("ctem-case-relevance-no-factors")).toBeTruthy();
    expect(screen.queryByTestId("ctem-case-relevance-sum")).toBeNull();
  });

  it("never calls a threat the analyst marked relevant 'not relevant' when no rule was recorded (review P3)", () => {
    render(threat({ ...RELEVANCE, rule: null, relevant: true }, 30, 50));
    fireEvent.click(screen.getByTestId("ctem-case-why-tile-relevance"));
    const rule = screen.getByTestId("ctem-case-relevance-rule");
    expect(rule.getAttribute("data-rule")).toBe("none");
    expect(rule.textContent).toContain("marked it relevant");
    expect(rule.textContent).not.toContain("Not relevant");
  });

  it("keeps the tile a plain fact without a structured record", () => {
    render(threat(null));
    expect(screen.getByTestId("ctem-case-why-tile-relevance").tagName).toBe("LI");
  });
});

describe("why now names the qualifying rule (#5355 point 2)", () => {
  it("names the PIR rule when the PIR qualified a threat under the bar (acceptance 2)", () => {
    const c = threat({ ...RELEVANCE, rule: "pir_bar", decisive: "pir" }, 46, 50);
    expect(caseWhyNowReasons(c, NOW)).toEqual(["relevant_pir"]);
    render(c);
    const line = screen.getByTestId("ctem-case-attention-why-now").textContent ?? "";
    expect(line).toContain("Ransomware");
    expect(line).not.toContain("46");
  });

  it("names the decisive factor when the score qualified it, never the tile's figures", () => {
    expect(caseWhyNowReasons(threat(RELEVANCE), NOW)).toEqual(["relevant_score"]);
    render(threat(RELEVANCE));
    expect(screen.getByTestId("ctem-case-attention-why-now").textContent).not.toContain("61");
  });

  it("names the exploited and exposed floor", () => {
    expect(caseWhyNowReasons(threat({ ...RELEVANCE, rule: "exploited_exposed" }, 30, 50), NOW)).toEqual(["relevant_exploited"]);
  });

  it("keeps the plain reason on a record without a rule", () => {
    expect(caseWhyNowReasons(threat({ ...RELEVANCE, rule: null }), NOW)).toEqual(["relevant"]);
    expect(caseWhyNowReasons(threat(null), NOW)).toEqual(["relevant"]);
  });
});

describe("a threat case opened on a PIR match names it (#6024)", () => {
  const OPENING = { id: "pir--1", name: "Ransomware", score: 75, bar: 75, entity: "Operator X" };

  function unscored(): CtemCaseDetail {
    return { ...threat(null), scoping: null, opening_pir: OPENING } as CtemCaseDetail;
  }

  it("names the PIR, the score against the bar and the entity before scoping, never 'not scored'", () => {
    const c = unscored();
    expect(caseNothingMatched(c)).toBe(false);
    expect(caseWhyNowReasons(c, NOW)).toEqual(["pir_match"]);
    expect(casePirMatch(c)).toEqual({ name: "Ransomware", score: 75, bar: 75, entity: "Operator X" });
    render(c);
    const line = screen.getByTestId("ctem-case-attention-why-now").textContent ?? "";
    expect(line).toContain("Ransomware");
    expect(line).toContain("Operator X");
    expect(line).toContain("75");
    expect(line).not.toContain("not scored");
    expect(screen.getByTestId("ctem-case-why-tile-pir").textContent).toContain("75 / 75");
  });

  it("keeps the PIR after scoping, with the relevance record's PIR figures and name", () => {
    const c = { ...threat(RELEVANCE), opening_pir: { ...OPENING, name: null, score: 70 } } as CtemCaseDetail;
    expect(casePirMatch(c)).toEqual({ name: "Ransomware", score: 75, bar: 75, entity: "Operator X" });
    expect(caseWhyNowReasons(c, NOW)).toEqual(["pir_match", "relevant_score"]);
    render(c);
    expect(screen.getByTestId("ctem-case-why-tile-pir").textContent).toContain("75 / 75");
    expect(screen.getByTestId("ctem-case-why-tile-relevance")).toBeTruthy();
  });

  it("says the PIR once when the PIR rule qualified the case", () => {
    const c = { ...threat({ ...RELEVANCE, rule: "pir_bar", decisive: "pir" }, 46, 50), opening_pir: OPENING } as CtemCaseDetail;
    expect(caseWhyNowReasons(c, NOW)).toEqual(["pir_match"]);
  });

  it("has no PIR match on a case whose signals carry no PIR read", () => {
    expect(casePirMatch(threat(RELEVANCE))).toBeNull();
    expect(caseNothingMatched({ ...threat(null), scoping: null } as CtemCaseDetail)).toBe(true);
  });
});
