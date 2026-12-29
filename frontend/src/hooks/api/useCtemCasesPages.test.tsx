// The Cases list reads every page of GET /ctem-cases (#2377): the API caps a page at 200, so a
// deployment with more cases showed only the first 200. The other pages are read in parallel, and
// the bulk routes (200 ids a call) get a larger selection in runs.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

import {
  CTEM_CASES_PAGE,
  chunkIds,
  readAllCtemCases,
  useBulkUpdateCtemCases,
  useCtemCases,
  useCtemScopedCases,
  useDeleteCtemCases,
} from "@/hooks/api/useCtemCasesApi";
import { api } from "@/lib/api";
import { testQueryClient, withProviders } from "@/testing/providers";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

const TOTAL = 514;
const ALL = Array.from({ length: TOTAL }, (_, i) => ({ id: `c-${String(i).padStart(3, "0")}`, state: "open" }));

/** A mocked API holding TOTAL cases, one page per (limit, offset). */
function serve(path: string) {
  const url = new URL(path, "http://x");
  const limit = Number(url.searchParams.get("limit") ?? 50);
  const offset = Number(url.searchParams.get("offset") ?? 0);
  return Promise.resolve({
    vertical: "default",
    counts: { open: TOTAL, triaged: 0, remediating: 0 },
    cases: ALL.slice(offset, offset + limit),
    details_unavailable: [],
  });
}

beforeEach(() => {
  get.mockReset();
  post.mockReset();
});

describe("readAllCtemCases", () => {
  it("reads every page and keeps each case once", async () => {
    get.mockImplementation(serve as never);
    const list = await readAllCtemCases();
    expect(list.cases).toHaveLength(TOTAL);
    expect(new Set(list.cases.map((c) => c.id)).size).toBe(TOTAL);
    expect(get.mock.calls.map(([p]) => p)).toEqual([
      "/ctem-cases?limit=200&offset=0",
      "/ctem-cases?limit=200&offset=200",
      "/ctem-cases?limit=200&offset=400",
    ]);
  });

  it("reads one page when the cases fit in it", async () => {
    get.mockResolvedValue({ vertical: "default", counts: { open: 3 }, cases: ALL.slice(0, 3), details_unavailable: [] } as never);
    const list = await readAllCtemCases("asset=web-01");
    expect(list.cases).toHaveLength(3);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith("/ctem-cases?limit=200&offset=0&asset=web-01");
  });

  it("keeps a case seen on two pages once", async () => {
    get.mockImplementation(((path: string) =>
      serve(path).then((page) => (path.includes("offset=200") ? { ...page, cases: [ALL[199], ...page.cases] } : page))) as never);
    const list = await readAllCtemCases();
    expect(list.cases).toHaveLength(TOTAL);
  });

  it("reads the demo copies listed past the counts (#3475)", async () => {
    // 190 live cases counted, 30 demo copies listed but in no count: 220 rows.
    const rows = ALL.slice(0, 220);
    get.mockImplementation(((path: string) => {
      const url = new URL(path, "http://x");
      const offset = Number(url.searchParams.get("offset") ?? 0);
      return Promise.resolve({ vertical: "default", counts: { open: 190 }, cases: rows.slice(offset, offset + 200), details_unavailable: [] });
    }) as never);
    const list = await readAllCtemCases("include_demo=true");
    expect(list.cases).toHaveLength(220);
    expect(get.mock.calls.map(([p]) => p)).toEqual([
      "/ctem-cases?limit=200&offset=0&include_demo=true",
      "/ctem-cases?limit=200&offset=200&include_demo=true",
    ]);
  });

  it("reads past the counted pages until a page is short (#3475)", async () => {
    // 400 counted, 450 rows: the counted pages end full at 400, one more page brings the last 50.
    const rows = ALL.slice(0, 450);
    get.mockImplementation(((path: string) => {
      const url = new URL(path, "http://x");
      const offset = Number(url.searchParams.get("offset") ?? 0);
      return Promise.resolve({ vertical: "default", counts: { open: 400 }, cases: rows.slice(offset, offset + 200), details_unavailable: [] });
    }) as never);
    const list = await readAllCtemCases("include_demo=true");
    expect(list.cases).toHaveLength(450);
    expect(get).toHaveBeenCalledTimes(3);
  });

  it("reads no tail page past an exact full page without the demo filter", async () => {
    // 200 live cases, no demo filter: the first page is the whole list, no empty page is read.
    get.mockResolvedValue({ vertical: "default", counts: { open: 200 }, cases: ALL.slice(0, 200), details_unavailable: [] } as never);
    const list = await readAllCtemCases();
    expect(list.cases).toHaveLength(200);
    expect(get).toHaveBeenCalledTimes(1);
  });
});

describe("the case list hooks", () => {
  it("useCtemCases holds every case of a 3-page list", async () => {
    get.mockImplementation(serve as never);
    const { result } = renderHook(() => useCtemCases(), { wrapper: withProviders(testQueryClient()) });
    await waitFor(() => expect(result.current.data?.cases).toHaveLength(TOTAL));
  });

  // #7307: the inventory pages read the Cases list's own mode, never `open_only` (it keeps accepted and mitigated cases).
  it.each([
    [{ assetId: "a-1" }, "asset_id=a-1"],
    [{ assetGroup: "g-1" }, "asset_group=g-1"],
    [{ primaryAsset: " Payments platform " }, "primary_asset=Payments+platform"],
  ])("useCtemScopedCases reads one server page of the cases on %o, by status (#5204, #6688, #7307)", async (scope, param) => {
    get.mockImplementation(serve as never);
    const query = { q: " nginx ", states: ["new", "validating"], sort: { key: "due", direction: "asc" as const } };
    const { result } = renderHook(() => useCtemScopedCases(scope, query, { offset: 25, limit: 25 }), { wrapper: withProviders(testQueryClient()) });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(get.mock.calls).toEqual([
      [`/ctem-cases?limit=25&offset=25&scope=all&f=status%3Anew&f=status%3Avalidating&q=nginx&list_sort=due&list_order=asc&${param}`],
    ]);
  });

  it("useCtemScopedCases reads nothing without its object", () => {
    renderHook(() => useCtemScopedCases({ primaryAsset: undefined }, { q: "", states: [], sort: null }, { offset: 0, limit: 25 }), {
      wrapper: withProviders(testQueryClient()),
    });
    expect(get).not.toHaveBeenCalled();
  });
});

describe("bulk changes past 200 cases", () => {
  it("chunkIds cuts in runs of 200", () => {
    expect(chunkIds(ALL.map((c) => c.id)).map((r) => r.length)).toEqual([CTEM_CASES_PAGE, CTEM_CASES_PAGE, 114]);
    expect(chunkIds([])).toEqual([]);
  });

  it("a bulk change is sent in runs and the answers merged", async () => {
    post.mockImplementation(((_path: string, body: { case_ids: string[] }) =>
      Promise.resolve({ updated: body.case_ids, failed: [] })) as never);
    const { result } = renderHook(() => useBulkUpdateCtemCases(), { wrapper: withProviders(testQueryClient()) });
    let answer: Awaited<ReturnType<typeof result.current.mutateAsync>> | undefined;
    await act(async () => {
      answer = await result.current.mutateAsync({ case_ids: ALL.map((c) => c.id), state: "remediating" });
    });
    expect(post).toHaveBeenCalledTimes(3);
    expect(answer?.updated).toHaveLength(TOTAL);
  });

  it("a delete past 200 cases is sent in runs and the counts added", async () => {
    post.mockImplementation(((_path: string, body: { case_ids: string[]; dry_run: boolean }) =>
      Promise.resolve({ dry_run: body.dry_run, count: body.case_ids.length, cases: [], unknown: [] })) as never);
    const { result } = renderHook(() => useDeleteCtemCases(), { wrapper: withProviders(testQueryClient()) });
    let answer: Awaited<ReturnType<typeof result.current.mutateAsync>> | undefined;
    await act(async () => {
      answer = await result.current.mutateAsync({ case_ids: ALL.map((c) => c.id), dry_run: true });
    });
    expect(post).toHaveBeenCalledTimes(3);
    expect(post.mock.calls.every(([, body]) => (body as { case_ids: string[] }).case_ids.length <= CTEM_CASES_PAGE)).toBe(true);
    expect(answer).toMatchObject({ dry_run: true, count: TOTAL });
  });
});
