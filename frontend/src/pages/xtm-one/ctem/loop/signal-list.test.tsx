// The Signals page (#1263): routes, filters in the URL,
// the loop trace as a section of the page and the empty states.

import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import type { CtemSignal, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import CtemSignals from "../../CtemSignals";
import SignalsConfiguration from "./SignalsConfiguration";
import { readSignalsView, selectAllScope, signalsHref } from "./signals-route";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

// The Sources tab of the configuration is for administrators: one test signs in as one, the others keep the provider's user.
const auth = vi.hoisted(() => ({ admin: false }));
vi.mock("@/hooks/useAuth", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/hooks/useAuth")>();
  return { ...original, useAuth: () => ({ ...original.useAuth(), ...(auth.admin ? { isAdmin: true } : {}) }) };
});

// The tabs register palette commands; the palette is not under test here.
vi.mock("@/lib/commands/CommandsProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/commands/CommandsProvider")>()),
  useCommandSections: () => {},
}));

const get = vi.mocked(api.get);

// The bulk bar shows two actions inline from 1440 px, one below (UX round 2 on #1521, B1).
const originalMatchMedia = window.matchMedia;
function setCompactToolbar(compact: boolean) {
  window.matchMedia = ((query: string) => ({
    matches: compact && query === "(max-width: 1439px)",
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
}
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

const ID = "00000000-0000-0000-0000-000000000001";

function signal(n: number, over: Partial<CtemSignal> = {}): CtemSignal {
  return {
    id: `00000000-0000-0000-0000-${String(n).padStart(12, "0")}`,
    trigger_path: "new_exposure",
    trigger_path_label: "New exposure",
    lens: "outside",
    source: { provider: "shodan", external_id: `host-${n}` },
    subject: { kind: "asset", ref: `host-${n}.example.test`, label: `host-${n}.example.test` },
    observed_at: "2026-11-21T08:00:00Z",
    first_seen_at: "2026-11-21T08:00:00Z",
    last_seen_at: "2026-11-21T08:05:00Z",
    seen_count: 1,
    evidence: {},
    state: "to_validate",
    decision: null,
    case_id: null,
    recorded_via: "api",
    ...over,
  };
}

function path(over: Partial<CtemSignalPath>): CtemSignalPath {
  return { id: "x", label: "X", default_lens: "inside", listener: false, counts: {}, total: 0, configured: false, ...over };
}

const PATHS: CtemSignalPath[] = [
  path({ id: "new_exposure", label: "New exposure", default_lens: "outside", status: "enabled", sources: [{ provider: "shodan", kind: "pass", event: "A host appears", bound: true }] }),
  path({ id: "code_flaw", label: "Code flaw", status: "not_connected", sources: [{ provider: "aikido", kind: "listener", event: "A leaked secret issue", bound: false }] }),
];

function Probe() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

/** The destination modules answer of the next renderPage (#4787); reset after each test. */
const destinations: { answer: unknown } = { answer: { modules: [], not_supported_text: "" } };

function renderPage(
  entry: string,
  list: { total: number; counts: Record<string, number>; signals: CtemSignal[]; opencti_wait?: unknown },
  paths = PATHS,
  cases?: { state: string }[],
) {
  get.mockImplementation(async (url: string) => {
    if (url.startsWith("/exposure-findings/destination-modules")) return destinations.answer;
    if (url.startsWith("/ctem-signals/paths")) return { paths };
    if (url.startsWith("/ctem-cases")) {
      if (!cases) throw new Error("no cases read in this test");
      return { vertical: "ctem", counts: {}, cases, details_unavailable: [] };
    }
    if (url.startsWith(`/ctem-signals/${ID}`)) return signal(1);
    return list;
  });
  renderWithProviders(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/ctem/signals" element={<CtemSignals />} />
        <Route path="/ctem/signals/:tab" element={<CtemSignals />} />
        <Route path="/ctem/signals/configuration/:tab" element={<SignalsConfiguration />} />
      </Routes>
      <Probe />
    </MemoryRouter>,
  );
}

const location = () => screen.getByTestId("location").textContent ?? "";

/** The exact figure is said when the keyboard reaches the element. */
async function exactOnFocus(element: HTMLElement, exact: string) {
  act(() => element.focus());
  expect((await screen.findByRole("tooltip")).textContent).toBe(exact);
  act(() => element.blur());
}

afterEach(() => {
  get.mockReset();
  auth.admin = false;
  destinations.answer = { modules: [], not_supported_text: "" };
});

describe("signals routes", () => {
  it("puts the state, the path and the open signal in the URL", () => {
    expect(signalsHref()).toBe("/ctem/signals");
    expect(signalsHref({ state: "watchlist", path: "code_flaw" })).toBe("/ctem/signals?state=watchlist&s_f_path=code_flaw");
    expect(readSignalsView(new URLSearchParams("state=bogus&s_f_path=code_flaw&signal=abc"))).toEqual({ state: null, path: "code_flaw", signal: "abc", recordedSince: null });
    // #4492: a home funnel stage view and the 72 h tile's window read back; an unreadable time reads as none.
    expect(signalsHref({ state: "in_scope", recordedSince: "2026-12-06T18:00:00.000Z" })).toBe("/ctem/signals?state=in_scope&recorded_since=2026-12-06T18%3A00%3A00.000Z");
    expect(readSignalsView(new URLSearchParams("state=validated&recorded_since=nope"))).toMatchObject({ state: "validated", recordedSince: null });
    // #4241: the signals of a closed case are a view of their own, so the tab's count opens its rows.
    expect(readSignalsView(new URLSearchParams("state=case_closed")).state).toBe("case_closed");
  });
});

describe("Signals page", () => {
  it("lists every signal of the state, the API's counts on the filter, and opens a loop trace on the page", async () => {
    const signals = Array.from({ length: 3 }, (_, i) => signal(i + 1));
    renderPage("/ctem/signals?state=to_validate", { total: 3, counts: { to_validate: 3, new: 2 }, signals });
    const rows = await screen.findAllByTestId("ctem-signal-row");
    expect(rows).toHaveLength(3);
    expect(get).toHaveBeenCalledWith(expect.stringContaining("state=to_validate"));
    fireEvent.click(rows[0]);
    await waitFor(() => expect(location()).toContain("signal="));
    const trace = await screen.findByTestId("ctem-loop-trace");
    // The trace opens in the side sheet, out of the page flow: nothing is inserted above the table,
    // so the table stays the page's last block and keeps its own scroller (UX r2 B1 on #1272).
    const sheet = screen.getByRole("dialog", { name: "Loop trace" });
    expect(sheet.contains(trace)).toBe(true);
    expect(sheet.contains(rows[0])).toBe(false);
    expect(trace.contains(screen.getByTestId("ctem-loop-trace-scroll"))).toBe(true);
    fireEvent.click(screen.getByTestId("ctem-loop-trace-close"));
    await waitFor(() => expect(location()).not.toContain("signal="));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // #6237 (Sam, 19 Dec 2026): a New row waiting for reconcile shows the bare type in the Signal type column, and
  // "Waiting for reconcile" only under State and why; the type never repeats a state.
  it("shows the bare type for a new row waiting for reconcile, the state only under State and why", async () => {
    const waiting = signal(1, {
      trigger_path: "new_vulnerability",
      trigger_path_label: "New vulnerability on a running version",
      lens: "inside",
      state: "new",
      decision: null,
    });
    renderPage("/ctem/signals?state=new", { total: 1, counts: { new: 1 }, signals: [waiting] });
    const [row] = await screen.findAllByTestId("ctem-signal-row");
    expect(within(row).getByText("New vulnerability on a running version")).toBeTruthy();
    expect(within(row).getByText("Waiting for reconcile")).toBeTruthy();
    expect(row.textContent).not.toMatch(/reconciled|version not verified|not found in inventory/);
    expect(row.textContent?.match(/Waiting for reconcile/g)).toHaveLength(1);
  });

  // #6237: OpenCTI not answering is said once at the page level, with the number of signals waiting; no row says it.
  it("says once that OpenCTI is not answering, with the signals waiting for it", async () => {
    const waiting = signal(1, { state: "new", decision: { incomplete: true, waiting_for: "opencti" } as CtemSignal["decision"] });
    renderPage("/ctem/signals", {
      total: 1,
      counts: { new: 1 },
      signals: [waiting],
      opencti_wait: { count: 1234, since: "2026-12-19T03:00:00Z", last_attempt: "2026-12-19T04:50:00Z" },
    });
    const notice = await screen.findByTestId("ctem-signals-opencti-wait");
    expect(notice.textContent).toContain("OpenCTI is not answering");
    expect(notice.textContent).toContain("1.2K signals wait");
    await exactOnFocus(within(notice).getByTestId("exact-count"), "1,234");
    const [row] = await screen.findAllByTestId("ctem-signal-row");
    expect(row.textContent).not.toMatch(/OpenCTI|retries stopped|Check again/);
  });

  // #7323: OpenCTI answers and nobody can read it: the page and the row say the account is missing, never an outage.
  it("says that no account can read OpenCTI, not that OpenCTI is down", async () => {
    const waiting = signal(1, {
      state: "new",
      decision: { incomplete: true, waiting_for: "opencti", reconcile: { cve_lookup: "no reader" } } as CtemSignal["decision"],
    });
    auth.admin = true;
    renderPage("/ctem/signals", {
      total: 1,
      counts: { new: 1 },
      signals: [waiting],
      opencti_wait: { count: 0, since: null, last_attempt: null, no_account: 1021, no_account_since: "2026-12-20T03:00:00Z" },
    });
    const notice = await screen.findByTestId("ctem-signals-opencti-no-account");
    expect(notice.textContent).toContain("No account can read OpenCTI");
    expect(notice.textContent).toContain("1K signals wait");
    await exactOnFocus(within(notice).getByTestId("exact-count"), "1,021");
    expect(notice.textContent).toContain("Give the Run as user of the OpenCTI source");
    expect(within(notice).getByRole("link", { name: "View sources" })).toBeTruthy();
    expect(screen.queryByTestId("ctem-signals-opencti-wait")).toBeNull();
    const [row] = await screen.findAllByTestId("ctem-signal-row");
    expect(row.textContent).toContain("No OpenCTI account");
    expect(row.textContent).not.toContain("not answering");
  });

  it("tells a reader who is not an administrator whom to ask, never to change a setting they cannot reach", async () => {
    renderPage("/ctem/signals", {
      total: 1,
      counts: { new: 1 },
      signals: [signal(1, { state: "new" })],
      opencti_wait: { count: 0, since: null, last_attempt: null, no_account: 3, no_account_since: "2026-12-20T03:00:00Z" },
    });
    const notice = await screen.findByTestId("ctem-signals-opencti-no-account");
    expect(notice.textContent).toContain("3 signals wait in New. Ask an administrator to give XTM One an account that can read OpenCTI.");
    expect(notice.textContent).not.toContain("Run as");
    expect(within(notice).queryByRole("link")).toBeNull();
    // A count drawn whole has nothing more to say: it is no tab stop.
    expect(within(notice).queryByTestId("exact-count")).toBeNull();
  });

  it("draws no OpenCTI notice when nothing waits for it", async () => {
    renderPage("/ctem/signals", { total: 1, counts: { to_validate: 1 }, signals: [signal(1)], opencti_wait: null });
    await screen.findAllByTestId("ctem-signal-row");
    expect(screen.queryByTestId("ctem-signals-opencti-wait")).toBeNull();
    expect(screen.queryByTestId("ctem-signals-opencti-no-account")).toBeNull();
  });

  it("closes the loop trace on Escape", async () => {
    const signals = [signal(1)];
    renderPage(`/ctem/signals?signal=${signals[0].id}`, { total: 1, counts: { to_validate: 1 }, signals });
    expect(await screen.findByRole("dialog", { name: "Loop trace" })).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(location()).not.toContain("signal="));
  });

  it("says no source is connected when nothing exists, the table's empty statement alone", async () => {
    renderPage("/ctem/signals", { total: 0, counts: {}, signals: [] }, [PATHS[1]]);
    expect(await screen.findByText("No signal yet: no source is connected.")).toBeTruthy();
    // No paths line and no link under it (Sam, 23 Nov 2026, #1344): the strip and the Sources tab carry them.
    expect(screen.queryByTestId("ctem-signal-empty-paths")).toBeNull();
    expect(screen.queryByTestId("ctem-signal-sources-link")).toBeNull();
  });

  // #1505: unmatched signals are dismissed in one call, the selected rows or every one of the state.
  it("dismisses every unmatched signal of the state in one call", async () => {
    const signals = Array.from({ length: 3 }, (_, i) => signal(i + 1));
    const post = vi.mocked(api.post);
    post.mockResolvedValue({ matched: 120, counts: { changed: 120, skipped: 0, discarded: 120 } });
    // The page holds 3 rows; the server counts 120: "select all" reaches past the page.
    renderPage("/ctem/signals?state=to_validate", { total: 120, counts: { to_validate: 120 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select every row on this page" })[0]);
    const bar = await screen.findByTestId("ctem-signals-bulk-actions");
    fireEvent.click(within(bar).getByRole("button", { name: /select all 120/ }));
    fireEvent.click(within(screen.getByTestId("ctem-signals-bulk-actions")).getByTestId("ctem-signals-dismiss"));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/ctem-signals/triage", { action: "dismiss", filter: { state: "to_validate" } }),
    );
    post.mockReset();
  });

  // Review on #1521: "select all" covers what the table shows, never rows its filters hide.
  it("sends the trigger path filter with select all, and offers no select all under a search or a source filter", async () => {
    expect(selectAllScope(new URLSearchParams("state=to_validate"))).toEqual({});
    expect(selectAllScope(new URLSearchParams("s_f_path=new_exposure"))).toEqual({ trigger_path: "new_exposure" });
    expect(selectAllScope(new URLSearchParams("s_f_path=new_exposure&s_f_path=code_flaw"))).toBeNull();
    expect(selectAllScope(new URLSearchParams("s_f_source=shodan"))).toBeNull();
    expect(selectAllScope(new URLSearchParams("s_q=host-1"))).toBeNull();

    // 30 signals of the path (the server's total under the filter), 2 of another: the server answers
    // the first 25 of the path, "select all 30" names the path (#3158).
    const signals = Array.from({ length: 25 }, (_, i) => signal(i + 1));
    const post = vi.mocked(api.post);
    post.mockResolvedValue({ matched: 30, counts: { changed: 30, skipped: 0, discarded: 30 } });
    renderPage("/ctem/signals?state=to_validate&s_f_path=new_exposure", { total: 30, counts: { to_validate: 32 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    expect(get).toHaveBeenCalledWith(expect.stringContaining("trigger_path=new_exposure"));
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select every row on this page" })[0]);
    const bar = await screen.findByTestId("ctem-signals-bulk-actions");
    fireEvent.click(within(bar).getByRole("button", { name: /select all 30/ }));
    fireEvent.click(within(screen.getByTestId("ctem-signals-bulk-actions")).getByTestId("ctem-signals-dismiss"));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/ctem-signals/triage", {
        action: "dismiss",
        filter: { state: "to_validate", trigger_path: "new_exposure" },
      }),
    );
    post.mockReset();
  });

  it("offers no select all while the table is searched", async () => {
    const signals = Array.from({ length: 3 }, (_, i) => signal(i + 1));
    renderPage("/ctem/signals?state=to_validate&s_q=host", { total: 3, counts: { to_validate: 120 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select every row on this page" })[0]);
    const bar = await screen.findByTestId("ctem-signals-bulk-actions");
    expect(within(bar).queryByRole("button", { name: /select all/ })).toBeNull();
  });

  it("checks the selected rows again by id", async () => {
    setCompactToolbar(false);
    const signals = Array.from({ length: 2 }, (_, i) => signal(i + 1));
    const post = vi.mocked(api.post);
    post.mockResolvedValue({ matched: 1, counts: { changed: 0, skipped: 0, to_validate: 1 } });
    renderPage("/ctem/signals?state=to_validate", { total: 2, counts: { to_validate: 2 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select this row" })[0]);
    fireEvent.click(await screen.findByTestId("ctem-signals-recheck"));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/ctem-signals/triage", { action: "recheck", ids: [expect.any(String)] }));
    expect(screen.queryByTestId("ctem-signals-restore")).toBeNull();
    post.mockReset();
  });

  // UX round 1 on #1521, B2: a dismissed signal stays dismissed on a re-check, so a selection of
  // dismissed signals alone is offered Restore, never Check again or Dismiss.
  // #7548: what the platform set aside is held the same way.
  it.each(["dismissed_by_user", "set_aside_by_platform"])("offers only Restore for a selection of %s signals", async (reason_code) => {
    const dismissed = { state: "discarded" as const, decision: { reason_code } as CtemSignal["decision"] };
    const signals = Array.from({ length: 2 }, (_, i) => signal(i + 1, dismissed));
    renderPage("/ctem/signals?state=discarded", { total: 2, counts: { discarded: 2 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select this row" })[0]);
    const bar = await screen.findByTestId("ctem-signals-bulk-actions");
    expect(within(bar).getByTestId("ctem-signals-restore")).toBeTruthy();
    expect(within(bar).queryByTestId("ctem-signals-recheck")).toBeNull();
    expect(within(bar).queryByTestId("ctem-signals-dismiss")).toBeNull();
    expect(within(bar).queryByRole("button", { name: "More actions" })).toBeNull();
  });

  it("says nothing changed instead of a success when a triage changes no signal", async () => {
    setCompactToolbar(false);
    const signals = [signal(1)];
    const post = vi.mocked(api.post);
    post.mockResolvedValue({ matched: 1, counts: { changed: 0, skipped: 1 } });
    renderPage("/ctem/signals?state=to_validate", { total: 1, counts: { to_validate: 1 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select this row" })[0]);
    fireEvent.click(await screen.findByTestId("ctem-signals-recheck"));
    expect(await screen.findByText("No signal changed")).toBeTruthy();
    expect(screen.queryByText(/checked again/)).toBeNull();
    post.mockReset();
  });

  // UX round 2 on #1521, B1: at 1080 a selection keeps the toolbar on one 32 px row, so one
  // action shows inline and the others are rows of More actions.
  it("shows one bulk action inline below 1440 px, the rest under More actions", async () => {
    setCompactToolbar(true);
    const signals = Array.from({ length: 2 }, (_, i) => signal(i + 1));
    renderPage("/ctem/signals?state=to_validate", { total: 2, counts: { to_validate: 2 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    // Every row of the state selected: no "select all" link, so one action shows inline.
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select every row on this page" })[0]);
    const bar = await screen.findByTestId("ctem-signals-bulk-actions");
    expect(within(bar).getByTestId("ctem-signals-dismiss")).toBeTruthy();
    expect(within(bar).queryByTestId("ctem-signals-recheck")).toBeNull();
    expect(within(bar).getByRole("button", { name: "More actions" })).toBeTruthy();
  });

  // UX round 4 on #1521, B1: at 1080 with a trigger path filter and a selection, the "select all N"
  // link takes the inline slot and every action is a row of More actions, so the bar keeps one row.
  it("moves every bulk action under More actions below 1440 px while select all is offered", async () => {
    setCompactToolbar(true);
    const signals = Array.from({ length: 8 }, (_, i) => signal(i + 1));
    renderPage("/ctem/signals?state=to_validate&s_f_path=new_exposure", { total: 8, counts: { to_validate: 9 }, signals });
    await screen.findAllByTestId("ctem-signal-row");
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Select this row" })[0]);
    const bar = await screen.findByTestId("ctem-signals-bulk-actions");
    expect(within(bar).getByRole("button", { name: /select all 8/ })).toBeTruthy();
    expect(within(bar).queryByTestId("ctem-signals-dismiss")).toBeNull();
    expect(within(bar).queryByTestId("ctem-signals-recheck")).toBeNull();
    expect(within(bar).getByRole("button", { name: "More actions" })).toBeTruthy();
    // Once every row of the path is selected, the link is gone and one action is back inline.
    fireEvent.click(within(bar).getByRole("button", { name: /select all 8/ }));
    expect(within(screen.getByTestId("ctem-signals-bulk-actions")).getByTestId("ctem-signals-dismiss")).toBeTruthy();
  });

  // #3158: one page of compact rows from the server, its filters, search and sort sent, and the
  // Filters panel's counts from the server's facets, every source listed whatever the page holds.
  it("reads one page from the server with the table's filters and draws the server's facet counts", async () => {
    const signals = [signal(1)];
    get.mockImplementation(async (url: string) => {
      if (url.startsWith("/ctem-signals/paths")) return { paths: PATHS };
      return {
        total: 1,
        counts: { to_validate: 1 },
        signals,
        facets: {
          trigger_path: { new_exposure: 1300, code_flaw: 4 },
          source: { shodan: 1300, opencti: 5700, aikido: 4 },
          state: { to_validate: 5000, watchlist: 2000 },
        },
      };
    });
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals?s_q=host&s_f_source=shodan&s_sort=subject:asc"]}>
        <Routes>
          <Route path="/ctem/signals" element={<CtemSignals />} />
        </Routes>
      </MemoryRouter>,
    );
    await screen.findAllByTestId("ctem-signal-row");
    const listCall = get.mock.calls.map(([url]) => String(url)).find((url) => url.startsWith("/ctem-signals?") && url.includes("view=row"));
    const sent = new URLSearchParams(listCall!.split("?")[1]);
    expect(sent.get("view")).toBe("row");
    expect(sent.get("facets")).toBe("true");
    expect(sent.get("limit")).toBe("25");
    expect(sent.get("q")).toBe("host");
    expect(sent.getAll("source_provider")).toEqual(["shodan"]);
    expect(sent.get("sort")).toBe("subject");
    expect(sent.get("direction")).toBe("asc");
    // The state tabs count every signal of the server (facets.state), not the page.
    expect(await screen.findByRole("radio", { name: /All.*7/ })).toBeTruthy();
  });

  it("says the sources are connected and nothing was seen when one is", async () => {
    renderPage("/ctem/signals", { total: 0, counts: {}, signals: [] });
    await waitFor(() =>
      expect(screen.getByText("No signal seen yet: your sources are connected and nothing reached the loop.")).toBeTruthy(),
    );
  });
});

describe("Signals summary strip", () => {
  const paths: CtemSignalPath[] = [
    { ...PATHS[0], count_30d: 4, total: 9 },
    { ...PATHS[1], count_30d: 1, total: 1 },
  ];

  it("sits under the header, above the list, with the key row's counts and the connected sources' logos", async () => {
    renderPage("/ctem/signals", { total: 10, counts: { to_validate: 3, new: 2, case_opened: 1, watchlist: 4 }, signals: [] }, paths, []);
    const strip = await screen.findByTestId("ctem-signals-summary");
    const sourcesButton = screen.getByTestId("ctem-signals-configuration");
    expect(sourcesButton.compareDocumentPosition(strip) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await waitFor(() => expect(within(strip).getByText("5")).toBeTruthy());
    expect(within(strip).getByText("10 signals in all")).toBeTruthy();
    expect(within(strip).getByText("3")).toBeTruthy();
    expect(within(strip).getByText("2 new")).toBeTruthy();
    expect(within(strip).getByText("1/2")).toBeTruthy();
    const logos = within(screen.getByRole("list", { name: "1 source connected" })).getAllByRole("listitem");
    expect(logos.map((l) => l.getAttribute("data-provider"))).toEqual(["shodan"]);
  });

  it("draws its counts compact, the exact ones when Tab reaches the card", async () => {
    renderPage("/ctem/signals", { total: 1033, counts: { new: 1022, to_validate: 11 }, signals: [] }, paths, []);
    const strip = await screen.findByTestId("ctem-signals-summary");
    expect(await within(strip).findByText("1K signals in all")).toBeTruthy();
    expect(within(strip).getByText("1K new")).toBeTruthy();
    await exactOnFocus(within(strip).getByRole("button", { name: /Unmatched/ }), "1,022 new");
  });

  it("counts the signals with a case and, under them, the open cases the Cases page counts, never the watchlist (#1935)", async () => {
    // 7 signals feed 2 open cases; a resolved and an accepted-risk case are not open, as on the Cases page.
    const cases = [{ state: "new" }, { state: "remediating" }, { state: "resolved" }, { state: "accepted_risk" }];
    renderPage("/ctem/signals", { total: 12, counts: { case_opened: 7, watchlist: 5 }, signals: [] }, paths, cases);
    const strip = await screen.findByTestId("ctem-signals-summary");
    const card = await within(strip).findByRole("button", { name: /Signals with a case/ });
    await waitFor(() => expect(within(card).getByText("2 open cases")).toBeTruthy());
    expect(within(card).getByText("7")).toBeTruthy();
    expect(within(strip).queryByText(/Cases opened/)).toBeNull();
    expect(within(strip).queryByText(/on the watchlist/)).toBeNull();
    fireEvent.click(card);
    await waitFor(() => expect(location()).toBe("/ctem/signals?state=case_opened"));
  });

  it("keeps the case subtitle pending, never an invented 0, when the cases read fails", async () => {
    renderPage("/ctem/signals", { total: 1, counts: { case_opened: 1 }, signals: [] }, paths);
    const strip = await screen.findByTestId("ctem-signals-summary");
    const card = await within(strip).findByRole("button", { name: /Signals with a case/ });
    expect(within(card).queryByText(/open case/)).toBeNull();
  });

  it("keeps the four cards footerless, the logos and the Sources link on the fourth card's subtitle line (UX r4 B2 on #1272)", async () => {
    renderPage("/ctem/signals", { total: 10, counts: { to_validate: 3 }, signals: [] }, paths);
    const strip = await screen.findByTestId("ctem-signals-summary");
    expect(within(strip).getAllByTestId("stat-card-value")).toHaveLength(4);
    expect(within(strip).queryAllByTestId("stat-card-footer")).toHaveLength(0);
    const sources = within(strip).getByTestId("ctem-signals-summary-sources");
    expect(sources.closest("p")).not.toBeNull();
    expect(within(sources).getByTestId("ctem-signals-summary-sources-link").textContent).toBe("Sources");
  });

  it("opens the signals on the state a card names", async () => {
    renderPage("/ctem/signals", { total: 3, counts: { to_validate: 3 }, signals: [] }, paths);
    const strip = await screen.findByTestId("ctem-signals-summary");
    const card = await within(strip).findByRole("button", { name: /Unmatched/ });
    fireEvent.click(card);
    await waitFor(() => expect(location()).toBe("/ctem/signals?state=to_validate"));
  });

  it("links the Paths tab of the configuration from the connected sources card", async () => {
    renderPage("/ctem/signals", { total: 0, counts: {}, signals: [] }, paths);
    fireEvent.click(await screen.findByTestId("ctem-signals-summary-sources-link"));
    await waitFor(() => expect(location()).toBe("/ctem/signals/configuration/paths"));
  });
});

describe("Signals configuration page (#4640)", () => {
  it("draws no tabs on the list and opens the configuration's Overview tab from the Configuration button", async () => {
    renderPage("/ctem/signals", { total: 0, counts: {}, signals: [] });
    expect(screen.queryByRole("tablist")).toBeNull();
    const button = await screen.findByTestId("ctem-signals-configuration");
    expect(button.textContent).toContain("Configuration");
    expect(screen.queryByTestId("ctem-signals-sources-count")).toBeNull();
    fireEvent.click(button);
    await waitFor(() => expect(location()).toBe("/ctem/signals/configuration/overview"));
    expect(await screen.findByTestId("ctem-signals-configuration-page")).toBeTruthy();
  });

  it("draws its own page: the back link first, the title, four tabs with the Overview first, no summary strip", async () => {
    renderPage("/ctem/signals/configuration/paths", { total: 0, counts: {}, signals: [] });
    const page = await screen.findByTestId("ctem-signals-configuration-page");
    const back = within(page).getByRole("button", { name: "Back to Signals" });
    expect(page.firstElementChild).toBe(back);
    expect(within(page).getByRole("heading", { name: "Signals configuration" })).toBeTruthy();
    expect(within(page).getAllByRole("tab").map((t) => t.textContent?.trim())).toEqual(["Overview", "Sources", "Paths", "Destinations"]);
    expect(await within(page).findByTestId("ctem-signal-sources-page")).toBeTruthy();
    expect(screen.queryByTestId("ctem-signals-summary")).toBeNull();
    expect(screen.queryByTestId("ctem-signals-page")).toBeNull();
    fireEvent.click(back);
    await waitFor(() => expect(location()).toBe("/ctem/signals"));
    expect(await screen.findByTestId("ctem-signals-page")).toBeTruthy();
  });

  it("opens the former sources link of one path on that path's page (#4686 slice 3a)", async () => {
    renderPage("/ctem/signals/sources?path=code_flaw", { total: 0, counts: {}, signals: [] });
    await waitFor(() => expect(location()).toBe("/ctem/signals/configuration/paths/code_flaw"));
  });

  it("shows each destination's live state, never Coming (#4787)", async () => {
    auth.admin = true;
    const view = (module: string, state: string) => ({
      module,
      state,
      kinds: ["vulnerability"],
      filterable: module !== "opencti",
      sync_id: state === "on" ? "s-1" : null,
      run_as_user_id: null,
      filters: {},
      destination:
        state === "on"
          ? // #5267: the stat tiles show once the destination has run; a never-run card shows "No run yet".
            { sync_id: "s-1", state: "ok", pushed: 12, withdrawn: 1, rejected: 0, error: "", last_run_at: "2026-12-01T10:00:00Z", last_success_at: "2026-12-01T10:00:00Z", purged_providers: [] }
          : null,
    });
    destinations.answer = { modules: [view("opencrq", "on"), view("opencti", "off"), view("openaev", "not_supported")], not_supported_text: "" };
    renderPage("/ctem/signals/configuration/destinations", { total: 0, counts: {}, signals: [] });
    await waitFor(() => expect(screen.getAllByTestId("ctem-signals-destination-state")).toHaveLength(3));
    const cards = screen.getAllByTestId("ctem-signals-destination");
    expect(cards.map((c) => [c.getAttribute("data-module"), c.getAttribute("data-state")])).toEqual([
      ["opencrq", "on"],
      ["opencti", "off"],
      ["openaev", "not_supported"],
    ]);
    expect(screen.queryByText("Coming")).toBeNull();
    expect(within(cards[0]).getByTestId("ctem-destination-counts").textContent).toContain("12");
    expect(within(cards[1]).getByTestId("ctem-destination-enable")).toBeTruthy();
    expect(within(cards[2]).queryByTestId("ctem-destination-enable")).toBeNull();
  });

  it("lists only the added sources, paths as a plain count, with no fixed column width (#4686)", async () => {
    auth.admin = true;
    get.mockImplementation(async (url: string) => {
      if (url.startsWith("/integrations")) return [];
      if (url.startsWith("/ctem-signals/added-sources/catalog")) {
        return { providers: [{ provider: "aikido", needs_integration: true, kinds: ["secret"], paths: ["code_flaw"], sources: [] }] };
      }
      if (url.startsWith("/ctem-signals/added-sources")) {
        expect(url).toContain("limit=25");
        return {
          total: 1,
          offset: 0,
          limit: 25,
          sources: [
            { provider: "aikido", integration_id: "i1", name: "Aikido", status: "connected", paused: false, origin: "person", created_by: null, created_at: null, paths: ["code_flaw", "new_exposure"] },
          ],
        };
      }
      if (url.startsWith("/ctem-signals/paths")) return { paths: PATHS };
      return { total: 0, counts: {}, signals: [] };
    });
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals/configuration/sources"]}>
        <Routes>
          <Route path="/ctem/signals/configuration/:tab" element={<SignalsConfiguration />} />
        </Routes>
      </MemoryRouter>,
    );
    const row = await screen.findByTestId("ctem-signals-source-row");
    // A plain count, never N/N (#4686 refinement point 2).
    expect(within(row).getByTestId("ctem-signals-source-paths").textContent).toBe("2 paths");
    expect(within(row).getByTestId("ctem-signals-source-state").getAttribute("data-state")).toBe("reading");
    expect(within(row).queryByRole("switch")).toBeNull();
    expect(screen.getByTestId("ctem-signals-add-source")).toBeTruthy();
    const table = row.closest("table") as HTMLTableElement;
    // UX r1 B2: a read-only table carries no required marker.
    expect(within(table).queryByLabelText("Required")).toBeNull();
    // UX r1 B3: no header holds a fixed px width, so the table fits the 844 px card at 1080 in ja (measured in the lab).
    for (const th of Array.from(table.querySelectorAll("th"))) expect(th.style.width).toBe("");
  });

  it("says why the last read of a source failed on its State (#7331)", async () => {
    auth.admin = true;
    const run = { started_at: "2026-12-30T05:30:00Z", finished_at: "2026-12-30T05:30:05Z", read: 0, written: 0, skipped: 0, error: "HTTP 403" };
    const source = { provider: "defender", integration_id: "i1", name: "Defender", status: "connected", state: "error", paused: false, origin: "person", created_by: null, created_at: null, paths: ["new_vulnerability"], findings_reader: true, last_run: run };
    get.mockImplementation(async (url: string) => {
      if (url.startsWith("/integrations")) return [];
      if (url.startsWith("/ctem-signals/added-sources/catalog")) return { providers: [] };
      if (url.startsWith("/ctem-signals/added-sources")) return { total: 1, offset: 0, limit: 25, sources: [source] };
      if (url.startsWith("/ctem-signals/paths")) return { paths: PATHS };
      return { total: 0, counts: {}, signals: [] };
    });
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals/configuration/sources"]}>
        <Routes>
          <Route path="/ctem/signals/configuration/:tab" element={<SignalsConfiguration />} />
        </Routes>
      </MemoryRouter>,
    );
    const word = await screen.findByTestId("ctem-signals-source-state");
    expect(word.getAttribute("data-state")).toBe("error");
    // The row is the tab stop here and opens the source's page, which says the error too (#12070).
    expect(word.hasAttribute("tabindex")).toBe(false);
    fireEvent.focus(word);
    expect((await screen.findByRole("tooltip")).textContent).toContain("Last read failed: HTTP 403");
  });
});
