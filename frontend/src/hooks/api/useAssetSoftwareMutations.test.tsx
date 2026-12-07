// Attaching or removing a hand-typed software on an asset (#4025): a failure is
// shown once, by the asset page (toast) or the Add dialog (inline reason). The
// app MutationCache is mounted so its global error toast would show if it fired.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, screen } from "@testing-library/react";

import { useAttachAssetSoftware, useDetachAssetSoftware } from "@/hooks/api/useOrganizationAssetsApi";
import { api } from "@/lib/api";
import { testQueryClient, withProviders } from "@/testing/providers";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

const post = vi.mocked(api.post);
const del = vi.mocked(api.delete);
const detail = "500 Internal Server Error: database unavailable";

beforeEach(() => {
  post.mockReset();
  del.mockReset();
});

describe("asset software mutations", () => {
  it("a failed attach raises no global error toast", async () => {
    const client = testQueryClient({ appMutationCache: true });
    post.mockRejectedValue(new Error(detail));
    const { result } = renderHook(() => useAttachAssetSoftware("asset-1"), { wrapper: withProviders(client) });

    await expect(act(() => result.current.mutateAsync({ softwareId: "sw-1", version: "8.15.0" }))).rejects.toThrow(detail);

    const [mutation] = client.getMutationCache().getAll();
    expect(mutation.meta).toEqual({ suppressGlobalErrorToast: true });
    expect(screen.queryByText(detail)).toBeNull();
  });

  it("a failed remove raises no global error toast", async () => {
    const client = testQueryClient({ appMutationCache: true });
    del.mockRejectedValue(new Error(detail));
    const { result } = renderHook(() => useDetachAssetSoftware("asset-1"), { wrapper: withProviders(client) });

    await expect(act(() => result.current.mutateAsync({ softwareId: "sw-1", version: "8.15.0" }))).rejects.toThrow(detail);

    const [mutation] = client.getMutationCache().getAll();
    expect(mutation.meta).toEqual({ suppressGlobalErrorToast: true });
    expect(del).toHaveBeenCalledWith("/organization-context/software/sw-1/installations/asset-1?version=8.15.0");
    expect(screen.queryByText(detail)).toBeNull();
  });
});
