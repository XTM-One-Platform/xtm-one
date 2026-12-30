// SPDX-License-Identifier: Apache-2.0
// The empty Cases list and board (#12139, #7336): "No open case" only when every
// product answered, then what keeps the signals out of a case; a product that could
// not be read is named instead, on the list page and on the board. The API sends
// product ids ("openaev"), so the mocks do too and the text shows display names.

import { afterEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import CtemCases from "../CtemCases";
import { CasesBoard } from "./CasesBoard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn() },
}));

const auth = vi.hoisted(() => ({ isAdmin: true, isLoading: false, user: null }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => auth }));

const get = vi.mocked(api.get);
const ZERO = { needs_attention: 0, in_progress: 0, resolved: 0, accepted_risk: 0 };

function list(detailsUnavailable: string[], reasons?: Record<string, string>) {
  return { vertical: "cyber", counts: ZERO, cases: [], details_unavailable: detailsUnavailable, details_unavailable_reasons: reasons };
}

type CountRow = { state: string; reason_code: string | null; count: number };

/** An empty list whose signals are counted by *rows*; case opening on unless said. */
function signals(rows: CountRow[], { opening = true, unavailable = [] as string[] } = {}) {
  get.mockImplementation((path: string) => {
    if (path.startsWith("/ctem-signals/counts")) return Promise.resolve({ total: rows.reduce((n, r) => n + r.count, 0), group_by: [], rows });
    if (path.startsWith("/ctem-cases/opening")) return Promise.resolve({ vertical: "cyber", on: opening, waiting: 0 });
    return Promise.resolve(list(unavailable));
  });
}

const countsRead = () => get.mock.calls.some(([path]) => String(path).startsWith("/ctem-signals/counts"));
const page = (entry = "/ctem/cases") => <MemoryRouter initialEntries={[entry]}><CtemCases /></MemoryRouter>;

afterEach(() => {
  get.mockReset();
  auth.isAdmin = true;
});

describe("CasesBoard empty state", () => {
  it("says no open case, and what holds the signals, when every product answered", async () => {
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 3 }]);
    renderWithProviders(<MemoryRouter><CasesBoard /></MemoryRouter>);
    const empty = await screen.findByTestId("ctem-cases-board-empty");
    expect(empty.textContent).toBe("No open case");
    expect(await screen.findByTestId("ctem-cases-empty-guidance")).toHaveTextContent("3 signals are on the watchlist");
    // No all-clear mark while signals are held.
    expect(empty.querySelector("svg")).toBeNull();
  });

  it("draws the all-clear mark when signals were received and none is held", async () => {
    signals([{ state: "discarded", reason_code: "no_open_port", count: 3 }]);
    renderWithProviders(<MemoryRouter><CasesBoard /></MemoryRouter>);
    const empty = await screen.findByTestId("ctem-cases-board-empty");
    await waitFor(() => expect(empty.querySelector("svg")).not.toBeNull());
    expect(screen.queryByTestId("ctem-cases-empty-guidance")).toBeNull();
  });

  it("names the products that could not be read instead of the all-clear", async () => {
    get.mockResolvedValue(list(["opencti", "openaev"]));
    renderWithProviders(<MemoryRouter><CasesBoard /></MemoryRouter>);
    const empty = await screen.findByTestId("ctem-cases-board-empty");
    expect(empty.textContent).toBe("OpenCTI and OpenAEV could not be read, so open exposures there may be missing.");
    expect(screen.queryByText("No open case")).toBeNull();
  });
});

describe("CtemCases list empty state", () => {
  it("invites to connect a source when no signal was received", async () => {
    signals([]);
    renderWithProviders(page());
    expect(await screen.findByText("No open case")).toBeTruthy();
    expect(await screen.findByTestId("ctem-cases-empty-guidance")).toHaveTextContent("No signal received yet. Connect a source");
    expect(screen.getByRole("link", { name: "Connect a source" })).toHaveAttribute("href", "/ctem/signals/configuration/paths");
  });

  it("names the unknown criticality, its count, and opens the assets it is about", async () => {
    signals([
      { state: "watchlist", reason_code: "criticality_unknown", count: 168_666 },
      { state: "watchlist", reason_code: "below_severity_floor", count: 111_362 },
    ]);
    renderWithProviders(page());
    expect(await screen.findByTestId("ctem-cases-empty-guidance")).toHaveTextContent(
      "169K signals are on the watchlist because the criticality of their assets is unknown. Set asset criticality",
    );
    expect(screen.getByRole("link", { name: "Set asset criticality" })).toHaveAttribute("href", "/ctem/inventory?a_f_criticality=unknown");
    expect(screen.getByTestId("ctem-cases-empty").textContent).not.toMatch(/software|vulnerabilit/i);
  });

  // Every line draws its count compact from 1,000, the whole figure on hover and on focus.
  it.each([
    ["watchlist", "criticality_unknown"],
    ["watchlist", "below_severity_floor"],
    ["watchlist", "below_scope_threshold"],
    ["watchlist", "score_below_policy"],
    ["watchlist", null],
    ["to_validate", null],
  ])("draws a large count compact and gives the exact one (%s, %s)", async (state, reason) => {
    signals([{ state, reason_code: reason, count: 168_666 }]);
    renderWithProviders(page());
    const line = await screen.findByTestId("ctem-cases-empty-guidance");
    expect(line).toHaveTextContent(/^169K signals are /);
    act(() => within(line).getByTestId("ctem-exact-sentence").focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/^168,666 signals are /);
  });

  it.each([
    ["fr", "169 k signaux sont sous surveillance", "168 666 signaux sont sous surveillance"],
    ["es", "169 mil señales están en observación", "168.666 señales están en observación"],
    ["ja", "シグナル 16.9万 件が", "シグナル 168,666 件が"],
  ] as const)("draws the compact and the exact count in %s", async (locale, compact, exact) => {
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 168_666 }]);
    renderWithProviders(page(), { locale });
    // The catalog loads with the provider: give the first render more than the default second.
    await waitFor(() => expect(screen.getByTestId("ctem-cases-empty-guidance")).toHaveTextContent(compact), { timeout: 5000 });
    act(() => screen.getByTestId("ctem-exact-sentence").focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(exact);
  });

  it("draws a count under 1,000 as it is, with nothing more to show", async () => {
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 999 }]);
    renderWithProviders(page());
    expect(await screen.findByTestId("ctem-cases-empty-guidance")).toHaveTextContent(/^999 signals are /);
    expect(screen.queryByTestId("ctem-exact-sentence")).toBeNull();
  });

  it("offers a reader the assets, never an edit only an administrator has", async () => {
    auth.isAdmin = false;
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 2 }]);
    renderWithProviders(page());
    expect(await screen.findByRole("link", { name: "Show these assets" })).toHaveAttribute("href", "/ctem/inventory?a_f_criticality=unknown");
    expect(screen.queryByText("Set asset criticality")).toBeNull();
  });

  it("opens the exposure policy when the severity floor alone holds the signals", async () => {
    signals([{ state: "watchlist", reason_code: "below_severity_floor", count: 1 }]);
    renderWithProviders(page());
    expect(await screen.findByTestId("ctem-cases-empty-guidance")).toHaveTextContent(
      "1 signal is on the watchlist because its severity is below your exposure policy.",
    );
    expect(screen.getByRole("link", { name: "Open the exposure policy" })).toHaveAttribute("href", "/ctem/cases/configuration");
  });

  it("keeps the paused message while case opening is off", async () => {
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 2 }], { opening: false });
    renderWithProviders(page());
    expect(await screen.findByText("Case opening is off")).toBeTruthy();
    expect(screen.queryByTestId("ctem-cases-empty-guidance")).toBeNull();
  });

  it("says nothing of the signals on a narrower scope, and never counts them", async () => {
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 2 }]);
    renderWithProviders(page("/ctem/cases?state=closed"));
    expect(await screen.findByText("No case matches these filters")).toBeTruthy();
    expect(countsRead()).toBe(false);
  });

  it("never counts the signals when a product could not be read", async () => {
    signals([{ state: "watchlist", reason_code: "criticality_unknown", count: 2 }], { unavailable: ["opencti"] });
    renderWithProviders(page());
    expect(await screen.findByText("OpenCTI could not be read, so open exposures there may be missing.")).toBeTruthy();
    expect(countsRead()).toBe(false);
  });

  it("names the product that could not be read instead of the all-clear", async () => {
    get.mockResolvedValue(list(["openaev"]));
    renderWithProviders(<MemoryRouter><CtemCases /></MemoryRouter>);
    expect(await screen.findByText("OpenAEV could not be read, so open exposures there may be missing.")).toBeTruthy();
    expect(screen.queryByText("No open case")).toBeNull();
  });

  it("reads the sentence in French with the product named", async () => {
    get.mockResolvedValue(list(["opencti"]));
    renderWithProviders(<MemoryRouter><CtemCases /></MemoryRouter>, { locale: "fr" });
    // The French catalog loads with the provider: give the first render more than the default second.
    expect(await screen.findByText(/^OpenCTI n'a pas pu être lu\s:\sdes expositions ouvertes peuvent manquer\.$/, undefined, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText("Aucun cas ouvert")).toBeNull();
  });

  // #1852: the reason of each failed read is said in plain words, never as a missing right.
  it.each([
    ["rejected", "OpenCTI rejected your sign-in token, so open exposures there may be missing."],
    ["too_large", "OpenCTI could not answer because the query was too large, so open exposures there may be missing."],
    ["timeout", "OpenCTI did not answer in time, so open exposures there may be missing."],
    ["not_connected", "No OpenCTI connection could be used for this read, so open exposures there may be missing."],
    ["unavailable", "OpenCTI could not be read, so open exposures there may be missing."],
  ])("says why OpenCTI did not answer (%s)", async (reason, sentence) => {
    get.mockResolvedValue(list(["opencti"], { opencti: reason }));
    renderWithProviders(<MemoryRouter><CtemCases /></MemoryRouter>);
    expect(await screen.findByText(sentence)).toBeTruthy();
  });

  it("names each product with its own reason", async () => {
    get.mockResolvedValue(list(["opencti", "openaev"], { opencti: "too_large", openaev: "timeout" }));
    renderWithProviders(<MemoryRouter><CasesBoard /></MemoryRouter>);
    const empty = await screen.findByTestId("ctem-cases-board-empty");
    expect(empty.textContent).toBe(
      "OpenCTI could not answer because the query was too large, so open exposures there may be missing. OpenAEV did not answer in time, so open exposures there may be missing.",
    );
  });

  it("agrees the French verb with two products", async () => {
    get.mockResolvedValue(list(["opencti", "openaev"]));
    renderWithProviders(<MemoryRouter><CtemCases /></MemoryRouter>, { locale: "fr" });
    expect(await screen.findByText(/^OpenCTI et OpenAEV n'ont pas pu être lus\s:\sdes expositions ouvertes peuvent manquer\.$/, undefined, { timeout: 5000 })).toBeTruthy();
  });
});
