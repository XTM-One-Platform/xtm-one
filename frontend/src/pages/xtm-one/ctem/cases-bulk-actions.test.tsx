// The Start bulk action of the Cases list (S5c of #11545, retest of #11666):
// Start opens no dialog, so when every selected case is refused the refusal is
// an error toast naming each case with its rule, and the selection is kept.

import { describe, expect, it, vi } from "vitest";
import { act, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { CasesBulkActions } from "./CasesBulkActions";

const state = vi.hoisted(() => ({
  results: [] as { updated: string[]; failed: { id: string; reason: string }[] }[],
  decide: true,
  notCovered: [] as { name: string; devices: string[] }[],
}));

vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => ({ decide: state.decide, configure: false }) }));

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useMe: () => ({ data: { id: "u1" } }),
  useUserDirectory: () => ({ data: [] }),
}));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useBulkUpdateCtemCases: () => ({
    isPending: false,
    mutate: () => undefined,
    mutateAsync: () => Promise.resolve(state.results.shift() ?? { updated: [], failed: [] }),
  }),
  useMergeCtemCases: () => ({
    isPending: false,
    mutate: (_body: unknown, options: { onSuccess: (survivor: unknown) => void }) => options.onSuccess({ not_covered: state.notCovered }),
  }),
}));

const CASES = [
  { id: "c1", title: "Upgrade Apache HTTP Server to 2.4.62", owner_user_id: null },
  { id: "c2", title: "Patch OpenSSL", owner_user_id: "u2" },
] as unknown as CtemCaseSummary[];

describe("The Cases bulk bar for a CTEM viewer (#5130)", () => {
  it("draws no case action for a person without the CTEM decide right", () => {
    state.decide = false;
    try {
      const { container } = renderWithProviders(<MemoryRouter><CasesBulkActions cases={CASES} onDone={() => undefined} /></MemoryRouter>);
      expect(screen.queryByRole("button", { name: "Start" })).toBeNull();
      expect(screen.queryByTestId("ctem-cases-bulk-assign")).toBeNull();
      expect(screen.queryByTestId("ctem-cases-bulk-merge")).toBeNull();
      expect(container.textContent).toBe("");
    } finally {
      state.decide = true;
    }
  });
});

describe("Merge into an accepted risk (#6726)", () => {
  const merge = async (kept: string) => {
    const cases = CASES.map((c, i) => (i === 0 ? { ...c, state: kept } : c)) as CtemCaseSummary[];
    renderWithProviders(<MemoryRouter><CasesBulkActions cases={cases} onDone={() => undefined} /></MemoryRouter>);
    await act(async () => screen.getByTestId("ctem-cases-bulk-merge").click());
    const helper = screen.queryByText(/An issue the accepted risk does not cover is decided on its own/);
    const confirm = within(screen.getByRole("dialog")).getByRole("button", { name: "Merge 2 cases" });
    await act(async () => confirm.click());
    return helper;
  };

  it("says before and after the merge what the accepted risk does not take", async () => {
    state.notCovered = [{ name: "CVE-1", devices: ["srv-a", "srv-b", "srv-c", "srv-d", "srv-e"] }, { name: "CVE-2", devices: [] }];
    expect(await merge("accepted_risk")).not.toBeNull();
    expect(await screen.findByText("1 case merged")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: /Notifications/ })).toHaveTextContent(
      "2 issues the accepted risk does not cover are decided on their own: CVE-1 (srv-a, srv-b, srv-c, +2), CVE-2",
    );
  });

  it("says nothing of it for an open case", async () => {
    state.notCovered = [];
    expect(await merge("new")).toBeNull();
    expect(await screen.findByText("1 case merged")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: /Notifications/ })).not.toHaveTextContent("does not cover");
  });
});

describe("Start on the Cases list", () => {
  it("shows a refused toast with each case and its rule when every case is refused", async () => {
    state.results = [
      { updated: [], failed: [{ id: "c1", reason: "a resolved case cannot start" }] },
      { updated: [], failed: [{ id: "c2", reason: "an accepted risk needs its expiry first" }] },
    ];
    const onDone = vi.fn();
    renderWithProviders(<MemoryRouter><CasesBulkActions cases={CASES} onDone={onDone} /></MemoryRouter>);
    await act(async () => screen.getByRole("button", { name: "Start" }).click());
    expect(await screen.findByText("2 cases refused")).toBeInTheDocument();
    const toast = screen.getByRole("region", { name: /Notifications/ });
    expect(toast).toHaveTextContent("Upgrade Apache HTTP Server to 2.4.62: a resolved case cannot start");
    expect(toast).toHaveTextContent("Patch OpenSSL: an accepted risk needs its expiry first");
    expect(onDone).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("clears the selection with an updated toast when every case starts", async () => {
    state.results = [
      { updated: ["c1"], failed: [] },
      { updated: ["c2"], failed: [] },
    ];
    const onDone = vi.fn();
    renderWithProviders(<MemoryRouter><CasesBulkActions cases={CASES} onDone={onDone} /></MemoryRouter>);
    await act(async () => screen.getByRole("button", { name: "Start" }).click());
    expect(await screen.findByText("2 cases updated")).toBeInTheDocument();
    expect(onDone).toHaveBeenCalledTimes(1);
  });
});
