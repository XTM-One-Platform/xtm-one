// SPDX-License-Identifier: Apache-2.0
// #7337: a person opens a case by hand, from signals (what will happen is said first) or from nothing.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import CtemCases from "../CtemCases";
import { OpenCaseButton, OpenCaseFromSignalsDialog, OpenSignalCaseButton } from "./OpenCaseDialog";

const rights = vi.hoisted(() => ({ decide: true }));
vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => ({ decide: rights.decide, configure: false }) }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

const kase = (title: string, created: boolean, signals: string[], id: string | null = created ? null : `id-${title}`) => ({
  id,
  title,
  severity: "P3",
  created,
  signal_ids: signals,
});

function answer(preview: unknown, opened?: unknown) {
  post.mockImplementation((path: string) => {
    const value = path.endsWith("/preview") ? preview : opened;
    return value instanceof Error ? Promise.reject(value) : Promise.resolve(value);
  });
}

/** The app's query policy (`main.tsx`): a failed query throws to the page unless its hook opts out. */
const appQueryClient = () => new QueryClient({ defaultOptions: { queries: { retry: false, throwOnError: true } } });

function page(ui: React.ReactNode) {
  renderWithProviders(
    <MemoryRouter initialEntries={["/here"]}>
      <Routes>
        <Route path="/here" element={ui} />
        <Route path="/ctem/cases/:id" element={<p>the case page</p>} />
      </Routes>
    </MemoryRouter>,
    appQueryClient(),
  );
}

const reason = (value: string) => fireEvent.change(screen.getByLabelText(/Reason/), { target: { value } });

beforeEach(() => {
  rights.decide = true;
  get.mockResolvedValue({ items: [], total: 0 });
});
afterEach(() => {
  get.mockReset();
  post.mockReset();
});

describe("Open cases from signals", () => {
  it("says what opens, what is joined and what opens nothing, then sends the reason", async () => {
    const cases = [kase("Upgrade nginx", true, ["s1", "s2"]), kase("Patch OpenSSL", false, ["s3"])];
    const refused = [{ signal_id: "s4", label: "CVE-2026-1", code: "accepted_risk", case_id: null }];
    answer({ cases, refused }, { cases: [{ ...cases[0], id: "c1" }, cases[1]], refused });
    const onClose = vi.fn();
    const onOpened = vi.fn();
    page(<OpenCaseFromSignalsDialog signalIds={["s1", "s2", "s3", "s4"]} onClose={onClose} onOpened={onOpened} />);

    const opened = await screen.findByTestId("ctem-open-case-preview-opened");
    expect(opened).toHaveTextContent("Opens 1 case");
    expect(opened).toHaveTextContent("Upgrade nginx2 signals");
    expect(screen.getByTestId("ctem-open-case-preview-joined")).toHaveTextContent("Joins 1 open casePatch OpenSSL1 signal");
    expect(screen.getByTestId("ctem-open-case-preview-refused")).toHaveTextContent("1 signal opens no caseCVE-2026-1Its risk is accepted");

    const confirm = screen.getByTestId("ctem-open-case-confirm");
    // One case opens and one is joined: the button counts the one it opens.
    expect(confirm).toHaveTextContent("Open 1 case");
    expect(confirm).toBeDisabled();
    reason("  The auditor asked  ");
    await act(async () => confirm.click());
    expect(post).toHaveBeenLastCalledWith("/ctem-cases", { signal_ids: ["s1", "s2", "s3", "s4"], reason: "The auditor asked" });
    await waitFor(() => expect(onOpened).toHaveBeenCalled());
    expect(onClose).toHaveBeenCalled();
    expect(await screen.findByText("1 case opened")).toBeInTheDocument();
  });

  it("offers nothing to confirm when no signal opens a case", async () => {
    answer({ cases: [], refused: [{ signal_id: "s1", label: "CVE-2026-1", code: "already_in_case", case_id: "c1" }] });
    page(<OpenCaseFromSignalsDialog signalIds={["s1"]} onClose={vi.fn()} />);
    expect(await screen.findByTestId("ctem-open-case-preview-refused")).toHaveTextContent("Already in a case");
    expect(screen.queryByLabelText(/Reason/)).toBeNull();
    expect(screen.getByTestId("ctem-open-case-confirm")).toBeDisabled();
  });

  it("asks for fewer signals past 100, with no call to the server", () => {
    page(<OpenCaseFromSignalsDialog signalIds={Array.from({ length: 113 }, (_, i) => `s${i}`)} onClose={vi.fn()} />);
    expect(screen.getByRole("alert")).toHaveTextContent("You can open cases from 100 signals at most. 113 are selected: select fewer.");
    expect(screen.queryByText("Checking...")).toBeNull();
    expect(screen.getByTestId("ctem-open-case-confirm")).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
  });

  it("says that case opening is off", async () => {
    answer(Object.assign(new Error("server words"), { status: 409, detail: { code: "case_opening_paused", message: "server words" } }));
    page(<OpenCaseFromSignalsDialog signalIds={["s1"]} onClose={vi.fn()} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("An administrator turned case opening off");
    expect(screen.getByTestId("ctem-open-case-confirm")).toBeDisabled();
  });

  it("goes to the one case it opened, from the trace of a signal", async () => {
    const one = kase("Upgrade nginx", true, ["s1"]);
    answer({ cases: [one], refused: [] }, { cases: [{ ...one, id: "c1" }], refused: [] });
    page(<OpenSignalCaseButton signalId="s1" />);
    await act(async () => screen.getByTestId("ctem-loop-trace-open-a-case").click());
    await screen.findByTestId("ctem-open-case-preview-opened");
    reason("Known exposure");
    await act(async () => screen.getByRole("button", { name: "Open 1 case" }).click());
    const toCase = await screen.findByRole("button", { name: "Open case" });
    await act(async () => toCase.click());
    expect(await screen.findByText("the case page")).toBeInTheDocument();
  });
});

describe("Open a case no source reported", () => {
  it("sends the title, severity and assets, and lands on the case", async () => {
    get.mockImplementation((path: string) =>
      Promise.resolve(path.startsWith("/inventory/assets") ? { items: [{ id: "a1", name: "srv-a" }], total: 1 } : []),
    );
    answer(null, { cases: [kase("Open share", true, ["s1"], "c1")], refused: [] });
    page(<OpenCaseButton />);
    await act(async () => screen.getByTestId("ctem-cases-open-case").click());
    const dialog = screen.getByTestId("ctem-report-case-dialog");
    const confirm = within(dialog).getByTestId("ctem-report-case-confirm");
    expect(confirm).toBeDisabled();

    // The words of the Priority column, never the stored P1 to P3.
    expect(within(dialog).getByRole("combobox", { name: /Priority/ })).toHaveTextContent("Medium severity");
    fireEvent.change(within(dialog).getByLabelText(/Case title/), { target: { value: " Open share " } });
    const assets = within(dialog).getByRole("combobox", { name: /Affected assets/ });
    fireEvent.focus(assets);
    fireEvent.change(assets, { target: { value: "srv" } });
    fireEvent.click(await screen.findByRole("option", { name: "srv-a" }));
    expect(within(dialog).getByTestId("ctem-open-case-assets")).toHaveTextContent("srv-a");
    // The field is empty again and keeps the focus, ready for the next asset.
    const next = within(dialog).getByRole("combobox", { name: /Affected assets/ });
    expect(next).toHaveValue("");
    expect(next).toHaveFocus();
    reason("Found in a review");
    await act(async () => confirm.click());
    expect(post).toHaveBeenCalledWith("/ctem-cases", { title: "Open share", severity: "P3", asset_ids: ["a1"], reason: "Found in a review" });
    expect(await screen.findByText("the case page")).toBeInTheDocument();
  });

  it("keeps the form when the assets cannot be read, and reads them again on Retry", async () => {
    let fails = true;
    get.mockImplementation((path: string) => {
      if (!path.startsWith("/inventory/assets")) return Promise.resolve([]);
      return fails ? Promise.reject(Object.assign(new Error("boom"), { status: 500 })) : Promise.resolve({ items: [{ id: "a1", name: "srv-a" }], total: 1 });
    });
    page(<OpenCaseButton />);
    await act(async () => screen.getByTestId("ctem-cases-open-case").click());
    fireEvent.change(screen.getByLabelText(/Case title/), { target: { value: "Open share" } });
    const alert = await screen.findByRole("alert", {}, { timeout: 10_000 });
    expect(alert).toHaveTextContent("The assets could not be read");
    expect(screen.getByRole("combobox", { name: /Affected assets/ })).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText(/Case title/)).toHaveValue("Open share");

    fails = false;
    await act(async () => within(alert).getByRole("button", { name: "Retry" }).click());
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(screen.getByLabelText(/Case title/)).toHaveValue("Open share");
  }, 15_000);

  it("keeps the form when the teams cannot be read", async () => {
    get.mockImplementation((path: string) =>
      path === "/groups" ? Promise.reject(Object.assign(new Error("boom"), { status: 500 })) : Promise.resolve({ items: [], total: 0 }),
    );
    page(<OpenCaseButton />);
    await act(async () => screen.getByTestId("ctem-cases-open-case").click());
    fireEvent.change(screen.getByLabelText(/Case title/), { target: { value: "Open share" } });
    const alert = await screen.findByRole("alert", {}, { timeout: 10_000 });
    expect(alert).toHaveTextContent("The people and teams could not be read");
    expect(within(alert).getByRole("button", { name: "Retry" })).toBeEnabled();
    expect(screen.getByLabelText(/Case title/)).toHaveValue("Open share");
  }, 15_000);

  it("keeps the Cases page and the form when the teams the page had read cannot be read again", async () => {
    let teamReads = 0;
    get.mockImplementation((path: string) => {
      if (path === "/groups") return teamReads++ === 0 ? Promise.resolve([]) : Promise.reject(Object.assign(new Error("boom"), { status: 500 }));
      return Promise.resolve({ vertical: "cyber", counts: {}, cases: [], items: [], total: 0, details_unavailable: [] });
    });
    page(<CtemCases />);
    const button = await screen.findByTestId("ctem-cases-open-case");
    await waitFor(() => expect(teamReads).toBe(1));
    await act(async () => button.click());
    expect(await screen.findByText(/The people and teams could not be read/)).toBeInTheDocument();
    expect(teamReads).toBeGreaterThan(1);
    expect(screen.getByLabelText(/Case title/)).toBeInTheDocument();
  }, 15_000);

  it("keeps the form and says why when the risk is accepted", async () => {
    answer(null, Object.assign(new Error("server words"), { status: 409, detail: { code: "accepted_risk", message: "server words" } }));
    page(<OpenCaseButton />);
    await act(async () => screen.getByTestId("ctem-cases-open-case").click());
    fireEvent.change(screen.getByLabelText(/Case title/), { target: { value: "Open share" } });
    reason("Found in a review");
    await act(async () => screen.getByTestId("ctem-report-case-confirm").click());
    expect(await screen.findByRole("alert")).toHaveTextContent("This risk is already accepted");
    expect(screen.getByLabelText(/Case title/)).toHaveValue("Open share");
  });
});

it("draws no way to open a case without the CTEM decide right", () => {
  rights.decide = false;
  page(
    <>
      <OpenCaseButton />
      <OpenSignalCaseButton signalId="s1" />
    </>,
  );
  expect(screen.queryByRole("button")).toBeNull();
});
