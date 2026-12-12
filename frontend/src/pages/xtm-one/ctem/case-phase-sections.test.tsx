// Every decision inside its phase (#2798, Sam 28 Nov 2026): the scoping gate and
// the evidence requests in Scoping, the end-of-loop closes in "Re-test and
// closure", no standalone "Waits for a decision" block; each section left out
// while it holds nothing (#2786).

import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, within } from "@testing-library/react";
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

const { CaseClosure, CaseScoping, evidenceRequests, scopingRecordHasContent, scopingSummaryAddsValue } = await import("./CasePhaseSections");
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

  it("draws the record as one decision line: verdict chip, relevance chip, date (#5128)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping({ earlier_count: 1 })} />
      </MemoryRouter>,
    );
    const record = screen.getByTestId("ctem-case-scoping-verdict");
    expect(record.getAttribute("data-verdict")).toBe("proven affected");
    const chip = screen.getByTestId("ctem-case-scoping-verdict-chip");
    expect(chip).toHaveTextContent("Proven affected");
    expect(chip.getAttribute("data-tone")).toBe("red");
    expect(chip.getAttribute("data-icon")).toBe("circle-alert");
    const relevance = screen.getByTestId("ctem-case-scoping-relevance");
    expect(relevance).toHaveTextContent("Relevance 72 / 60");
    expect(relevance.getAttribute("data-tone")).toBe("green");
    const line = screen.getByTestId("ctem-case-scoping-line");
    expect(within(line).getByTestId("ctem-case-scoping-at")).toBeInTheDocument();
    // No grouped grid, no h4 headings (#5128).
    expect(within(record).queryByRole("heading")).toBeNull();
  });

  it.each([
    ["proven not affected", "green", "circle-check"],
    ["unproven", "yellow", "circle-question-mark"],
  ] as const)("draws a %s verdict in its tone and icon (#5128)", (verdict, tone, icon) => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping({ verdict })} />
      </MemoryRouter>,
    );
    const chip = screen.getByTestId("ctem-case-scoping-verdict-chip");
    expect(chip.getAttribute("data-tone")).toBe(tone);
    expect(chip.getAttribute("data-icon")).toBe(icon);
  });

  it("leaves the relevance chip out without a score, neutral when not relevant (#5128)", () => {
    const { unmount } = renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping({ relevance: { score: null, bar: null, relevant: null, override: null } })} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("ctem-case-scoping-relevance")).toBeNull();
    unmount();
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping({ relevance: { score: 40, bar: 60, relevant: false, override: null } })} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-scoping-relevance").getAttribute("data-tone")).toBe("neutral");
  });

  it("draws the applicable factors as chips with their score, never a not-applicable one (#5128)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({
            factors: [
              { name: "Sector", score: 0.8, applicable: true, basis: "finance targeted" },
              { name: "Region", score: null, applicable: false, basis: null },
              { name: "primary assets", score: 0.9, applicable: true, basis: null },
              { name: "Supply chain", score: 0.4, applicable: true, basis: null },
            ],
          })}
        />
      </MemoryRouter>,
    );
    const chips = screen.getAllByTestId("ctem-case-scoping-factor").map((chip) => chip.textContent ?? "");
    expect(chips).toHaveLength(3);
    expect(chips[0]).toContain("Sector: 0.8");
    expect(chips[1]).toContain("Primary assets: 0.9");
    expect(chips[2]).toContain("Supply chain: 0.4");
    expect(screen.getByTestId("ctem-case-scoping-factors")).not.toHaveTextContent("Region");
    // The basis is the chip's tip, focusable from the keyboard.
    expect(screen.getByLabelText("Sector: 0.8. finance targeted")).toBeInTheDocument();
  });

  it("draws one line per hunt, its source and result, three before the fold (#5128)", () => {
    const hunt = (source: string, result: string) => ({ source, query_summary: "process tree", window: "30d", result });
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({
            hunts: [hunt("defender", "2 hosts run it"), hunt("openaev", "no hit"), hunt("Intune", "no hit"), hunt("opencti", "sighted")],
          })}
        />
      </MemoryRouter>,
    );
    const lines = screen.getAllByTestId("ctem-case-scoping-hunt");
    expect(lines).toHaveLength(3);
    expect(lines[0]).toHaveTextContent("2 hosts run it");
    // Window and query sit in the tip, never on the line.
    expect(lines[0]).not.toHaveTextContent("process tree");
    expect(within(lines[0]).getByLabelText(/process tree · 30d/)).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-scoping-hunts-more")).toHaveTextContent("Show all (4)");
  });

  it("shows the summary only when it adds to the hunts and the relevance (#5128)", () => {
    expect(scopingSummaryAddsValue("Relevant: 72 against a bar of 60.", ["Relevance 72 / 60", "relevant 72 against a bar of 60"])).toBe(false);
    expect(scopingSummaryAddsValue("No hit", ["no hit"])).toBe(false);
    expect(scopingSummaryAddsValue("The vulnerable agent runs on the payment gateway only.", ["no hit"])).toBe(true);
    expect(scopingSummaryAddsValue(null, [])).toBe(false);
    // The fixture's summary restates the relevance: not drawn, kept in Details.
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping()} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("ctem-case-scoping-summary")).toBeNull();
    act(() => screen.getByTestId("ctem-case-scoping-details-toggle").click());
    expect(screen.getByTestId("ctem-case-scoping-details-summary")).toHaveTextContent("Relevant: 72 against a bar of 60.");
  });

  it("never draws the visible summary a second time in Details (#5132 UX r1 B2)", () => {
    const summary = "The vulnerable agent runs on the payment gateway only.";
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({ summary, earlier_count: 1, earlier: [{ verdict: "unproven", at: "2026-12-01T09:00:00Z", source: "note", summary: "No read yet." }] })}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-scoping-summary")).toHaveTextContent(summary);
    act(() => screen.getByTestId("ctem-case-scoping-details-toggle").click());
    expect(screen.getByTestId("ctem-case-scoping-details")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-scoping-details-summary")).toBeNull();
  });

  it("draws every scoping Details fact with the shared icon row, never a page-local <dt> (#5132 UX r1 B1)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({ earlier_count: 1, earlier: [{ verdict: "unproven", at: "2026-12-01T09:00:00Z", source: "note", summary: "No read yet." }] })}
        />
      </MemoryRouter>,
    );
    act(() => screen.getByTestId("ctem-case-scoping-details-toggle").click());
    const terms = within(screen.getByTestId("ctem-case-scoping-details")).getAllByRole("term");
    expect(terms.length).toBeGreaterThan(0);
    for (const term of terms) expect(term).toHaveAttribute("data-icon");
    const dir = join(process.cwd(), "src/pages/xtm-one/ctem");
    const dtRows = (file: string) => (readFileSync(join(dir, file), "utf8").match(/<dt[\s>]/g) ?? []).length;
    // The case record cards draw their Details rows through CaseDetailField alone.
    expect(dtRows("CasePhaseSections.tsx")).toBe(0);
    expect(dtRows("GateDecisionRecord.tsx")).toBe(1);
  });

  it("never draws the assets, keeps context and earlier verdicts in a closed Details (#5128)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({
            earlier_count: 1,
            earlier: [{ verdict: "unproven", at: "2026-12-01T09:00:00Z", source: "note", summary: "No read yet." }],
          })}
        />
      </MemoryRouter>,
    );
    const section = screen.getByTestId("ctem-case-scoping");
    expect(section).not.toHaveTextContent("srv-01");
    expect(section).not.toHaveTextContent("Assets in scope");
    expect(screen.queryByTestId("ctem-case-scoping-details")).toBeNull();
    expect(screen.queryByTestId("ctem-case-scoping-context")).toBeNull();
    const toggle = screen.getByTestId("ctem-case-scoping-details-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    act(() => toggle.click());
    expect(screen.getByTestId("ctem-case-scoping-context")).toHaveTextContent("Sector and Regions: FR");
    expect(screen.getByTestId("ctem-case-scoping-earlier")).toHaveTextContent("Unproven");
    expect(screen.getByTestId("ctem-case-scoping-earlier")).toHaveTextContent("No read yet.");
    expect(screen.getByTestId("ctem-case-scoping-details-hunts")).toHaveTextContent("process tree · 30d");
  });

  it("writes the context with the locale's colon and list separator (#4954 UX r2 B1, r3 B1)", () => {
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
      act(() => screen.getByTestId("ctem-case-scoping-details-toggle").click());
      const text = screen.getByTestId("ctem-case-scoping-context").textContent ?? "";
      unmount();
      return text;
    };
    const fr = contextText("fr");
    expect(fr).toContain("Actifs primaires\u00a0: fw-paris-01");
    expect(fr).not.toMatch(/[^\u00a0]: fw-paris-01/);
    const ja = contextText("ja");
    expect(ja).toContain("fw-paris-01");
    expect(ja.match(/、/g)?.length).toBe(2);
    expect(fr).toMatch(/Secteur, Régions et Actifs primaires/);
  });

  it("fits case 746ef85e in two visible lines: verdict, one hunt (#5128 DoD 7)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping
          state="analyzing"
          gates={[]}
          history={[]}
          scoping={scoping({
            relevance: null,
            factors: [],
            hunts: [{ source: "defender", query_summary: "device inventory", window: "30d", result: "1 device runs the affected version" }],
            summary: "1 device runs the affected version",
          })}
        />
      </MemoryRouter>,
    );
    const record = screen.getByTestId("ctem-case-scoping-verdict");
    expect(screen.getByTestId("ctem-case-scoping-line")).toBeInTheDocument();
    expect(screen.getAllByTestId("ctem-case-scoping-hunt")).toHaveLength(1);
    expect(screen.queryByTestId("ctem-case-scoping-relevance")).toBeNull();
    expect(screen.queryByTestId("ctem-case-scoping-factors")).toBeNull();
    expect(screen.queryByTestId("ctem-case-scoping-summary")).toBeNull();
    expect(record).not.toHaveTextContent("srv-01");
  });

  it("marks an older case's verdict read from a note as a chip on its line, no figure invented (#4954)", () => {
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
    expect(within(screen.getByTestId("ctem-case-scoping-line")).getByTestId("ctem-case-scoping-from-note")).toHaveTextContent("Read from a case note");
  });

  it("draws no run link, whatever run the record names (#5128)", () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/cases/case-1"]}>
        <CaseScoping state="analyzing" gates={[]} history={[]} scoping={scoping()} />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("link", { name: "Open the run" })).toBeNull();
    expect(screen.getByTestId("ctem-case-scoping")).not.toHaveTextContent("Open the run");
    expect(screen.queryByTestId("ctem-case-scoping-from-note")).toBeNull();
  });

  it("draws no 'Open the run' anywhere in the CTEM pages (#5128)", () => {
    const dir = join(process.cwd(), "src/pages/xtm-one/ctem");
    const writers = readdirSync(dir)
      .filter((name) => /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name))
      .filter((name) => readFileSync(join(dir, name), "utf8").includes('"Open the run"'));
    expect(writers).toEqual([]);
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

  it("is left out for a record that holds the verdict alone (Sam, 12 Dec 2026, #5132)", () => {
    const verdictOnly = scoping({ relevance: null, factors: [], hunts: [], summary: null, context_fields: [], assets: [] });
    const { container } = renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" history={[]} scoping={verdictOnly} />
      </MemoryRouter>,
    );
    expect(container.querySelector("[data-testid='ctem-case-scoping']")).toBeNull();
    expect(scopingRecordHasContent(verdictOnly)).toBe(false);
    // A not-applicable factor and an empty relevance say nothing either.
    expect(
      scopingRecordHasContent(
        scoping({ relevance: { score: null, bar: 60, relevant: false, override: null }, factors: [{ name: "Region", score: null, applicable: false, basis: null }], hunts: [], summary: "" }),
      ),
    ).toBe(false);
    // A summary that only restates the verdict adds nothing.
    expect(scopingRecordHasContent(scoping({ relevance: null, factors: [], hunts: [], summary: "Proven affected." }))).toBe(false);
  });

  it("is drawn for a record with a hunt, a score or a summary (#5132)", () => {
    const withHunt = scoping({ relevance: null, factors: [], summary: null });
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="analyzing" history={[]} scoping={withHunt} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-scoping")).toBeInTheDocument();
    expect(screen.getAllByTestId("ctem-case-scoping-hunt")).toHaveLength(1);
    expect(scopingRecordHasContent(scoping({ factors: [], hunts: [], summary: null }))).toBe(true);
    expect(scopingRecordHasContent(scoping({ relevance: null, factors: [], hunts: [], summary: "Seen on two hosts by the analyst." }))).toBe(true);
  });

  it("keeps the card for a waiting gate when the record holds the verdict alone (#5132)", () => {
    state.byId["wi-scope"] = OPEN("wi-scope");
    const verdictOnly = scoping({ relevance: null, factors: [], hunts: [], summary: null });
    renderWithProviders(
      <MemoryRouter>
        <CaseScoping state="waiting_decision" gates={[rec({})]} history={[]} scoping={verdictOnly} />
      </MemoryRouter>,
    );
    const section = screen.getByTestId("ctem-case-scoping");
    expect(within(section).queryByTestId("ctem-case-scoping-verdict")).toBeNull();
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
      "Relevance {score} / {bar}",
      "Relevance {score}",
      "Relevance override",
      "Hunt",
      "Evidence",
      "Summary",
      "Context read",
      "Earlier verdicts",
      "{label}: {value}",
    ];
    for (const catalog of [en, fr, es, ja] as Record<string, string>[])
      for (const key of keys) expect(catalog[key], `${key} is in every catalog`).toBeTruthy();
  });
});
