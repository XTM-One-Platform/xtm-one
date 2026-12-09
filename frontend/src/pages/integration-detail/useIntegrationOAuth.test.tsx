import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { HOSTILE_URLS } from "@/testing/hostile-urls";
import { testQueryClient, withProviders } from "@/testing/providers";
import { useIntegrationOAuth } from "./useIntegrationOAuth";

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
  const { result } = renderHook(() => useIntegrationOAuth(), { wrapper: withProviders(testQueryClient()) });
  await act(async () => result.current.start("i-1"));
  return result;
};

describe("useIntegrationOAuth", () => {
  it("sends the window to the provider's consent screen", async () => {
    await start("https://provider.example/oauth/authorize?client_id=x");
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://provider.example/oauth/authorize?client_id=x"));
    expect(get).toHaveBeenCalledWith("/integrations/i-1/authorize");
  });

  it.each(HOSTILE_URLS)("never follows %s, and says the sign-in could not start", async (_label, value) => {
    await start(value);
    await waitFor(() => expect(screen.queryByText("Could not start authorization flow.")).toBeTruthy());
    expect(assign).not.toHaveBeenCalled();
  });
});
