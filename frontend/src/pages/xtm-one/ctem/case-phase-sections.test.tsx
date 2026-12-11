// Every decision inside its phase (#2798, Sam 28 Nov 2026): the scoping gate and
// the evidence requests in Scoping, the end-of-loop closes in "Re-test and
// closure", no standalone "Waits for a decision" block; each section left out
// while it holds nothing (#2786).

import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseScopingRecord } from "@/hooks/api/useCtemCasesApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({ byId: {} as Record<string, unknown> }));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, user: { ctem_access: null } }) }));
vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItem: (id: string | null | undefined) => ({ data: id ? state.byId[id] : undefined, isLoading: false, refetch: vi.fn() }),
  useWorkItems: () => ({ data: undefined, isLoading: false, refetch: vi.fn() }),
}));
vi.mock("@/components/work-items/WorkItemDecisionCard", () => ({
  WorkItemDecisionCard: ({ item }: { item: { id: string } }) => <div data-testid="unified-decision-card" data-item={item.id} />,
}));

const { CaseClosure, CaseScoping, evidenceRequests } = await import("./CasePhaseSections");
const { isClosureDecision, isScopingDecision } = await import("./CaseWaitingGates");

const RUN_ID = "b9cb1204-01ae-4b4e-bf7c-880b8b027b92";

function rec(over: Partial<CtemCaseGateRecord>): CtemCaseGateRecord {
  return {
    key: "ctem.scoping.not_relevant",
    phase: "prioritization",
    status: "waiting",
    asked_at: "2026-11-28T06:00:00Z",
    asked_of: { type: "admins", name: null },
    asked_by_agent: null,
    deadline: null,
    answered_at: null,
    answered_by: null,
    surface: null,
    option: null,
    comment: null,
    reason: null,
    passed_at: null,
    wait_seconds: 600,
    decision_id: null,
    work_item_id: "wi-scope",
    decision_filed: true,
    recorded_on_case: true,
    next: null,
    ...over,
  };
}

function ev(over: Partial<CtemCaseEvent>): CtemCaseEvent {
  return { at: "2026-11-28T07:00:00Z", kind: "evidence_request", to: "open", reason: "confirm polkit version", evidence: "39 Linux servers", ...over } as CtemCaseEvent;
}

function scoping(over: Partial<CtemCaseScopingRecord> = {}): CtemCaseScopingRecord {
  return {
    verdict: "proven affected",
    relevance: { score: 72, bar: 60, relevant: true, override: null },
    factors: [
      { name: "Sector", score: 0.8, applicable: true, basis: "finance targeted" },
      { name: "Region", score: null, applicable: false, basis: null },
    ],
    assets: [{ name: "srv-01", primary: true, basis: "runs the product" }],
    hunts: [{ source: "Defender", query_summary: "process tree", window: "30d", result: "no hit" }],
    context_fields: ["sector", { name: "region", value: "FR" }],
    refs: { run_id: RUN_ID, task_id: null, stix_ids: [] },
    summary: "Relevant: 72 against a bar of 60.",
    source: "record",
    at: "2026-12-11T09:00:00Z",
    earlier_count: 0,
    earlier: [],
    ...over,
  };
}

const OPEN = (id: string) => ({ id, status: "blocked", needs_human: true, ask: { question: "Close?", options: [] } });

beforeEach(() => {
  state.byId = {};
});

describe("Which section owns a decision (#2798)", () => {
  it("puts the scoping gate and evidence decisions in Scoping, the end-of-loop closes in closure", () => {
    expect(isScopingDecision(rec({}))).toBe(true);
    expect(isScopingDecision(rec({ key: "ctem:evidence", phase: null }))).toBe(true);
    expect(isClosureDecision(rec({ key: "ctem.close_without_retest", phase: "validation" }))).toBe(true);
    expect(isClosureDecision(rec({ key: "ctem.accept_risk", phase: "remediation" }))).toBe(true);
    // A gate another section answers belongs to neither.
    expect(isScopingDecision(rec({ key: "ctem.analyst_review" }))).toBe(false);
    expect(isClosureDecision(rec({ key: "ctem.mobilize", phase: "remediation" }))).toBe(false);
  });
});

describe("evidenceRequests (#2798)", () => {
  it("keeps one request per fact with its newest status", () => {
    const history = [ev({}), ev({ at: "2026-11-28T08:00:00Z", to: "answered", evidence: null }), ev({ reason: "confirm kernel", evidence: "web-01" })];
    expect(evidenceRequests(history)).toEqual([
      { what: "confirm polkit version", assets: "39 Linux servers", status: "answered", at: "2026-11-28T08:00:00Z" },
      { what: "confirm kernel", assets: "web-01", status: "open", at: "2026-11-28T07:00:00Z" },
    ]);
    expect(evidenceRequests(undefined)).toEqual([]);
  });

  it("lists a request the platform closed as closed, its assets kept, never the stored marker (#4352)", () => {
    const history = [ev({}), ev({ at: "2026-11-28T08:00:00Z", actor: "system", to: "answered", evidence: "obsolete: case closed by the platform" })];
    expect(evidenceRequests(history)).toEqual([
      { what: "confirm polkit version", assets: "39 Linux servers", status: "closed", at: "2026-11-28T08:00:00Z" },
    ]);
  });

  it("reads the history newest first, as the API serves it: the newest event of each request wins (#4352)", () => {
    const history = [
      ev({ at: "2026-11-28T20:18:34Z", actor: "system", to: "answered", evidence: "obsolete: case closed by the platform" }),
      ev({ at: "2026-11-28T19:38:00Z", reason: "confirm kernel", to: "answered", evidence: null }),
      ev({ at: "2026-11-28T19:28:00Z", reason: "confirm kernel", evidence: "web-01" }),
      ev({ at: "2026-11-28T19:18:00Z" }),
    ];
    expect(evidenceRequests(history)).toEqual([
      { what: "confirm polkit version", assets: "39 Linux servers", status: "closed", at: "2026-11-28T20:18:34Z" },
      { what: "confirm kernel", assets: "web-01", status: "answered", at: "2026-11-28T19:38:00Z" },
    ]);
  });
});

describe("Scoping section (#2798)", () => {
  it("answers the waiting scoping gate in place, with no standalone card", () => {
    state.byId["wi-scope"] = OPEN("wi-scope");
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="waiting_decision" gates={[rec({})]} history={[]} />
      </MemoryRouter>,
    );
    const section = screen.getByTestId("ctem-case-scoping");
    expect(section).toHaveTextContent("Scoping");
    expect(within(section).getByTestId("ctem-case-waiting-gate")).toHaveTextContent("Close at scoping as not relevant");
    expect(within(section).getByTestId("unified-decision-card").getAttribute("data-item")).toBe("wi-scope");
  });

  it("lists the evidence requests with their assets", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[ev({})]} />
      </MemoryRouter>,
    );
    const row = screen.getByTestId("ctem-case-evidence-request");
    expect(row.getAttribute("data-status")).toBe("open");
    expect(row).toHaveTextContent("Evidence requested");
    expect(row).toHaveTextContent("confirm polkit version");
    expect(row).toHaveTextContent("On 39 Linux servers");
  });

  it("shows the decided scoping close as a record", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="resolved" gates={[rec({ status: "passed_automatically", passed_at: "2026-11-28T07:00:00Z", work_item_id: null })]} history={[]} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-scoping-record")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-waiting-gate")).toBeNull();
  });

  it("shows the scoping record on a relevant case with no gate (#4954)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping({ earlier_count: 1 })} />
      </MemoryRouter>,
    );
    const record = screen.getByTestId("ctem-case-scoping-verdict");
    expect(record.getAttribute("data-verdict")).toBe("proven affected");
    expect(record).toHaveTextContent("Proven affected");
    expect(screen.getByTestId("ctem-case-scoping-relevance")).toHaveTextContent("Relevance 72 against a bar of 60");
    expect(screen.getByTestId("ctem-case-scoping-factors")).toHaveTextContent("finance targeted");
    expect(screen.getByTestId("ctem-case-scoping-factors")).toHaveTextContent("Not applicable");
    expect(screen.getByTestId("ctem-case-scoping-assets")).toHaveTextContent("Primary asset");
    expect(screen.getByTestId("ctem-case-scoping-hunts")).toHaveTextContent("no hit");
    expect(screen.getByTestId("ctem-case-scoping-factors")).toHaveTextContent("Score 0.8");
    expect(screen.getByTestId("ctem-case-scoping-context")).toHaveTextContent("Context read: Sector and Regions: FR");
    expect(screen.getByTestId("ctem-case-scoping-earlier")).toHaveTextContent("1 earlier verdict in the history");
  });

  it("labels each list of the record with a visible heading (#4954 UX B1)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping()} />
      </MemoryRouter>,
    );
    for (const name of ["Relevance factors", "Assets in scope", "Hunts"]) {
      expect(screen.getByRole("heading", { name })).toBeInTheDocument();
      expect(screen.getByRole("region", { name })).toBeInTheDocument();
    }
  });

  it("writes the six factors and the profile fields in words, an unknown name as written (#4954 UX B3)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({
            factors: [
              { name: "primary assets", score: 0.9, applicable: true, basis: null },
              { name: "Supply chain", score: 0.4, applicable: true, basis: null },
            ],
            context_fields: ["primary_assets", "pir_ids", "custom_field"],
          })}
        />
      </MemoryRouter>,
    );
    const factors = screen.getByTestId("ctem-case-scoping-factors");
    expect(factors).toHaveTextContent("Primary assets");
    expect(factors).toHaveTextContent("Supply chain");
    expect(screen.getByTestId("ctem-case-scoping-context")).toHaveTextContent("Context read: Primary assets, PIRs, and custom_field");
  });

  it("writes the context line with the locale's colon and list separator (#4954 UX r2 B1, r3 B1)", () => {
    const contextText = (locale: string) => {
      const { unmount } = renderWithProviders(
        <MemoryRouter>
          <CaseScoping
            state="analyzing"
            gates={[]}
            history={[]}
            scoping={scoping({ context_fields: ["sector", "regions", { name: "primary_assets", value: "fw-paris-01" }] })}
          />
        </MemoryRouter>,
        { locale },
      );
      const text = screen.getByTestId("ctem-case-scoping-context").textContent ?? "";
      unmount();
      return text;
    };
    const fr = contextText("fr");
    expect(fr).toContain("Actifs primaires\u00a0: fw-paris-01");
    expect(fr).not.toMatch(/[^\u00a0]: fw-paris-01/);
    const ja = contextText("ja");
    expect(ja).toContain("fw-paris-01");
    expect(ja).not.toContain(", ");
    // r3 B1: conjunction, not unit: the ja fields are separated by 、, never run together with spaces.
    expect(ja.match(/、/g)?.length).toBe(2);
    expect(fr).toMatch(/Secteur, Régions et Actifs primaires/);
  });

  it("shows an older case's verdict note alone, no figure invented (#4954)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="resolved"
          gates={[]}
          history={[]}
          scoping={scoping({ verdict: "unproven", relevance: null, factors: [], assets: [], hunts: [], context_fields: [], source: "note", summary: "Verdict scoping: unproven. No read." })}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-scoping-verdict").getAttribute("data-source")).toBe("note");
    expect(screen.getByTestId("ctem-case-scoping-summary")).toHaveTextContent("Verdict scoping: unproven. No read.");
    expect(screen.queryByTestId("ctem-case-scoping-relevance")).toBeNull();
    expect(screen.queryByTestId("ctem-case-scoping-earlier")).toBeNull();
    // Retest (d): the verdict says in words it was read from a case note, next to its date.
    expect(screen.getByTestId("ctem-case-scoping-from-note")).toHaveTextContent("Read from a case note");
  });

  it("opens the analyst run the record names, and no run link without one (#4954 retest b)", () => {
    const { unmount } = renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/cases/case-1"]}>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping()} />
      </MemoryRouter>,
    );
    const section = screen.getByTestId("ctem-case-scoping");
    const links = within(section).getAllByRole("link", { name: "Open the run" });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", `/operations/executions/${RUN_ID}`);
    // A structured record is never marked as read from a note.
    expect(screen.queryByTestId("ctem-case-scoping-from-note")).toBeNull();
    unmount();

    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping({ refs: { run_id: null, task_id: null, stix_ids: [] } })} />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("link", { name: "Open the run" })).toBeNull();
  });

  it("draws no run link for the short run id a note names (#4954 UX r1 B1)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="resolved"
          gates={[]}
          history={[]}
          scoping={scoping({ source: "note", refs: { run_id: "1a2b3c4d", task_id: null, stix_ids: [] } })}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("link", { name: "Open the run" })).toBeNull();
    expect(screen.queryByTestId("ctem-case-scoping-run-link")).toBeNull();
  });

  it("writes the case run link in CaseRunLink alone (#4954 UX r1 B3)", () => {
    const dir = join(process.cwd(), "src/pages/xtm-one/ctem");
    const writers = readdirSync(dir)
      .filter((name) => /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name))
      .filter((name) => {
        const source = readFileSync(join(dir, name), "utf8");
        return source.includes("/operations/executions/") && source.includes('backLabel: "Back to Case"');
      });
    expect(writers).toEqual(["CaseRunLink.tsx"]);
  });

  it("translates the from-a-note marker in every catalog (#4954 retest d)", () => {
    for (const catalog of [en, fr, es, ja] as Record<string, string>[]) {
      expect(catalog["Read from a case note"]).toBeTruthy();
    }
    expect((fr as Record<string, string>)["Read from a case note"]).not.toBe("Read from a case note");
  });

  it("is left out while it holds nothing", () => {
    const { container } = renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[rec({ key: "ctem.close_without_retest", phase: "validation" })]} history={[]} />
      </MemoryRouter>,
    );
    expect(container.querySelector("[data-testid='ctem-case-scoping']")).toBeNull();
  });
});

describe("Re-test and closure section (#2798)", () => {
  it("answers a waiting close without re-test in place, never in Scoping", () => {
    state.byId["wi-close"] = OPEN("wi-close");
    const gates = [rec({ key: "ctem.close_without_retest", phase: "validation", work_item_id: "wi-close" })];
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="waiting_decision" gates={gates} history={[]} />
        <CaseClosure state="waiting_decision" gates={gates} history={[]} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("ctem-case-scoping")).toBeNull();
    const section = screen.getByTestId("ctem-case-closure");
    expect(section).toHaveTextContent("Re-test and closure");
    expect(within(section).getByTestId("unified-decision-card").getAttribute("data-item")).toBe("wi-close");
  });

  it("titles a decided closure gate by its short name, as Mobilization does (UX round 1 on #4838, B1)", () => {
    const gates = [
      rec({ key: "ctem.accept_risk", phase: "remediation", status: "passed_automatically", passed_at: "2026-11-28T07:00:00Z", work_item_id: null }),
      rec({ key: "ctem.close_without_retest", phase: "validation", status: "passed_automatically", passed_at: "2026-11-28T07:05:00Z", work_item_id: null }),
    ];
    renderWithProviders(
      <MemoryRouter>
        <CaseClosure state="resolved" gates={gates} history={[]} />
      </MemoryRouter>,
    );
    const lines = screen.getAllByTestId("ctem-case-closure-record-line").map((line) => line.textContent ?? "");
    expect(lines.some((line) => line.startsWith("Accept risk"))).toBe(true);
    expect(lines.some((line) => line.startsWith("Close without re-test"))).toBe(true);
    expect(screen.queryByText("Accept a residual risk beyond the policy cap")).toBeNull();
  });

  it("has every new word in the four catalogs", () => {
    const keys = [
      "Accept risk",
      "Close without re-test",
      "Close at scoping as not relevant",
      "When it runs alone, a case proven not relevant at scoping closes without a person.",
      "Asked for evidence",
      "Evidence requested",
      "Evidence received",
      "Evidence request closed",
      "Evidence requests",
      "On {assets}",
      "Re-test and closure",
      "Scoping",
      "Proven affected",
      "Proven not affected",
      "Unproven",
      "Relevance {score} against a bar of {bar}",
      "Relevance {score}",
      "Override: {reason}",
      "Relevance factors",
      "Factor",
      "Not applicable",
      "Assets in scope",
      "Asset",
      "Primary asset",
      "Hunts",
      "Hunt",
      "Context read: {fields}",
      "{label}: {value}",
      "{count, plural, one {# earlier verdict in the history} other {# earlier verdicts in the history}}",
    ];
    for (const catalog of [en, fr, es, ja] as Record<string, string>[])
      for (const key of keys) expect(catalog[key], `${key} is in every catalog`).toBeTruthy();
  });
});
