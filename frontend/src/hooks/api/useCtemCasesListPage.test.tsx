// The Cases list reads one page of GET /ctem-cases (#6141): it read every case the caller sees in parallel
// pages of 200 to show 25 (ctem.one: 1,328 cases, 7 requests of about 460 KB). The Open scope now asks the
// server once, with limit=25, and the server filters, sorts, counts and pages.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";

import { ctemCasesListParams, readEveryListCase, useCtemCasesListPage, type CtemCasesListQuery } from "@/hooks/api/useCtemCasesApi";
import { api } from "@/lib/api";
import { testQueryClient, withProviders } from "@/testing/providers";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);

const OPEN: CtemCasesListQuery = { scope: "open", toggles: [], filters: {}, q: "", sort: { key: "last_change", direction: "desc" }, group: null };

beforeEach(() => {
  get.mockReset();
});

describe("useCtemCasesListPage", () => {
  it("asks GET /ctem-cases once with limit=25 for the Open scope", async () => {
    get.mockResolvedValue({ vertical: "default", counts: {}, cases: [], total: 39, chip_counts: { open: 39 } });
    const { result } = renderHook(() => useCtemCasesListPage(OPEN, { offset: 0, limit: 25 }), { wrapper: withProviders(testQueryClient()) });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(get).toHaveBeenCalledTimes(1);
    const url = new URL(String(get.mock.calls[0][0]), "http://x");
    expect(url.pathname).toBe("/ctem-cases");
    expect(url.searchParams.get("limit")).toBe("25");
    expect(url.searchParams.get("offset")).toBe("0");
    expect(url.searchParams.get("scope")).toBe("open");
    expect(url.searchParams.get("list_sort")).toBe("last_change");
    expect(url.searchParams.get("list_order")).toBe("desc");
    expect(result.current.data?.chip_counts?.open).toBe(39);
  });
});

describe("ctemCasesListParams", () => {
  it("sends the toggles, the filters, the search and the grouping", () => {
    const params = new URLSearchParams(
      ctemCasesListParams({
        ...OPEN,
        toggles: ["mine", "overdue"],
        filters: { priority: ["critical", "high"], kev: ["yes"] },
        q: " nginx ",
        group: "phase",
        includeDemo: true,
      }),
    );
    expect(params.get("quick")).toBe("mine,overdue");
    expect(params.getAll("f")).toEqual(["kev:yes", "priority:critical", "priority:high"]);
    expect(params.get("q")).toBe("nginx");
    expect(params.get("group")).toBe("phase");
    expect(params.get("include_demo")).toBe("true");
    expect(params.has("columns")).toBe(false);
  });

  it("asks the Kanban's column counts by status (UX r1 B1 on #6147)", () => {
    const params = new URLSearchParams(ctemCasesListParams({ ...OPEN, scope: "all", columns: "state" }));
    expect(params.get("columns")).toBe("state");
  });
});

describe("readEveryListCase", () => {
  it("reads the matches of the list's state up to their total, never every case", async () => {
    get.mockImplementation((path: string) => {
      const url = new URL(path, "http://x");
      const offset = Number(url.searchParams.get("offset"));
      const total = 250;
      const cases = Array.from({ length: Math.min(200, total - offset) }, (_, i) => ({ id: `c-${offset + i}` }));
      return Promise.resolve({ cases, total, counts: { resolved: 1260, remediating: 250 } });
    });
    const rows = await readEveryListCase(OPEN);
    expect(rows).toHaveLength(250);
    expect(get).toHaveBeenCalledTimes(2);
  });
});
