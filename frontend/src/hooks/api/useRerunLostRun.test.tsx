// Re-running a lost run: the row reports every outcome inline, so a refusal
// (409) or a failure (500) raises no global error toast. The app MutationCache
// is mounted so its global error toast (the raw backend detail) would show here
// if it fired.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, screen } from "@testing-library/react";

import { useRerunLostRun } from "@/hooks/api/useHealthApi";
import { api } from "@/lib/api";
import { testQueryClient, withProviders } from "@/testing/providers";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const post = vi.mocked(api.post);

beforeEach(() => {
  post.mockReset();
});

describe("useRerunLostRun", () => {
  it("posts the re-run of the lost run", async () => {
    const client = testQueryClient({ appMutationCache: true });
    post.mockResolvedValue({ run_id: "run-1", rerun_as: "run-2" });
    const { result } = renderHook(() => useRerunLostRun(), { wrapper: withProviders(client) });

    await act(() => result.current.mutateAsync({ runId: "run-1" }));

    expect(post).toHaveBeenCalledWith("/health/lost-runs/run-1/rerun", {});
  });

  it.each([
    ["409", "Run is not lost"],
    ["500", "The worker queue did not answer in time"],
  ])("a %s raises no global error toast", async (_status, detail) => {
    const client = testQueryClient({ appMutationCache: true });
    post.mockRejectedValue(new Error(detail));
    const { result } = renderHook(() => useRerunLostRun(), { wrapper: withProviders(client) });

    await expect(act(() => result.current.mutateAsync({ runId: "run-1" }))).rejects.toThrow(detail);

    const [mutation] = client.getMutationCache().getAll();
    expect(mutation.meta).toEqual({ suppressGlobalErrorToast: true });
    expect(screen.queryByText(detail)).toBeNull();
  });
});
