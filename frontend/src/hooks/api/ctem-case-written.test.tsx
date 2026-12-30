// SPDX-License-Identifier: Apache-2.0
// The case page after a write (#7345): the answer holds less than the case read, so nothing the page shows goes away.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import { useCtemCase, useUpdateCtemCase } from "./useCtemCasesApi";

vi.mock("@/lib/api", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/api")>();
  return { ...original, api: { ...original.api, get: vi.fn(), patch: vi.fn() } };
});

const get = vi.mocked(api.get);
const patch = vi.mocked(api.patch);

const READ = {
  id: "c1",
  state: "new",
  affected_assets: { asset_count: 1 },
  history: [{ id: "e1", kind: "created", actor_type: "system" }],
};

describe("a write from the case page", () => {
  beforeEach(() => {
    get.mockReset();
    patch.mockReset();
  });

  it("keeps the devices and the history on the page, then reads the case again", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    get.mockResolvedValueOnce(READ);
    // The read after the write does not answer yet: what the page shows meanwhile is what is checked.
    get.mockReturnValue(new Promise(() => undefined));
    patch.mockResolvedValue({ id: "c1", state: "analyzing", history: [{ id: "e2", kind: "state" }] });

    const { result } = renderHook(() => ({ read: useCtemCase("c1"), write: useUpdateCtemCase("c1") }), { wrapper });
    await waitFor(() => expect(result.current.read.data).toEqual(READ));
    await act(async () => {
      await result.current.write.mutateAsync({ state: "analyzing" });
    });

    await waitFor(() => expect(result.current.read.data?.state).toBe("analyzing"));
    expect(result.current.read.data).toMatchObject({ affected_assets: READ.affected_assets, history: READ.history });
    expect(get).toHaveBeenCalledTimes(2);
  });
});
