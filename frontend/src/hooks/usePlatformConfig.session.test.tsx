// The platform config is asked with the session, and again when it changes: a
// deployment may answer the whole config to signed-in people only.

import { act, cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { clearAllTokens, setToken } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { PlatformProvider, usePlatformConfig } from "./usePlatformConfig";

const calls = vi.fn();

function Version() {
  return <p>version: {usePlatformConfig()?.platform_version ?? "none"}</p>;
}

beforeEach(() => {
  localStorage.clear();
  calls.mockReset().mockImplementation(async (_url: string, init?: RequestInit) => {
    const signedIn = !!(init?.headers as Record<string, string> | undefined)?.Authorization;
    return Response.json({ platform_mode: "xtm_one", platform_name: "XTM One", platform_og_image: "", platform_version: signedIn ? "1.2.3" : "" });
  });
  vi.stubGlobal("fetch", calls);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
});

it("asks without a session before sign-in, with it after, and without it after sign-out", async () => {
  renderWithProviders(<PlatformProvider><Version /></PlatformProvider>);
  await waitFor(() => expect(calls).toHaveBeenCalledTimes(1));
  expect(calls.mock.calls[0][1]).toBeUndefined();

  act(() => setToken("mine"));
  await screen.findByText("version: 1.2.3");
  expect(calls.mock.calls[1][1]).toEqual({ headers: { Authorization: "Bearer mine" } });

  act(() => clearAllTokens());
  await waitFor(() => expect(screen.queryByText("version: 1.2.3")).toBeNull());
});
