import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { HOSTILE_URLS } from "@/testing/hostile-urls";
import { testQueryClient, withProviders } from "@/testing/providers";
import { useMCPServerOAuth } from "./useMCPServerOAuth";

vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const assign = vi.fn();
const realLocation = window.location;

beforeEach(() => {
  assign.mockReset();
  Object.defineProperty(window, "location", { configurable: true, value: { ...realLocation, assign } });
});
afterEach(() => {
  Object.defineProperty(window, "location", { configurable: true, value: realLocation });
});

const start = async (authorize_url: string) => {
  get.mockResolvedValueOnce({ authorize_url });
  const { result } = renderHook(() => useMCPServerOAuth(), { wrapper: withProviders(testQueryClient()) });
  await act(async () => result.current.start("s-1"));
};

describe("useMCPServerOAuth", () => {
  it("sends the window to the provider's consent screen", async () => {
    await start("https://provider.example/oauth/authorize?client_id=x");
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://provider.example/oauth/authorize?client_id=x"));
    expect(get).toHaveBeenCalledWith("/mcp-servers/s-1/authorize");
  });

  it.each(HOSTILE_URLS)("never follows %s, and says the sign-in could not start", async (_label, value) => {
    await start(value);
    await waitFor(() => expect(screen.queryByText("Could not start authorization flow.")).toBeTruthy());
    expect(assign).not.toHaveBeenCalled();
  });

  it("names what the server refused", async () => {
    get.mockRejectedValueOnce(new Error("No OAuth endpoint is configured"));
    const { result } = renderHook(() => useMCPServerOAuth(), { wrapper: withProviders(testQueryClient()) });
    await act(async () => result.current.start("s-1"));
    await waitFor(() => expect(screen.queryByText("No OAuth endpoint is configured")).toBeTruthy());
  });
});
