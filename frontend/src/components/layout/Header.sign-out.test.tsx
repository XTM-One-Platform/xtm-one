// The Sign out button people click ends the session on the server too.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { getToken, setToken } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { Header } from "./Header";

vi.mock("./GlobalSearch", () => ({ GlobalSearch: () => null }));
vi.mock("./ManualTriggerButton", () => ({ ManualTriggerButton: () => null }));

const calls = vi.fn();

beforeEach(() => {
  localStorage.clear();
  calls.mockReset().mockImplementation(async () => new Response("{}", { status: 200 }));
  vi.stubGlobal("fetch", calls);
  // jsdom does not navigate; what the app stores and sends is what is checked.
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

it("the user menu's Sign out ends the session on the server and in the browser", () => {
  setToken("mine");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["me"], { id: "u1", full_name: "Ada", email: "a@example.com", role: "user" });
  renderWithProviders(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Header />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByTestId("user-menu-trigger"));
  fireEvent.click(screen.getByTestId("user-menu-sign-out"));

  const logouts = calls.mock.calls.filter(([url]) => String(url).endsWith("/auth/logout"));
  expect(logouts).toHaveLength(1);
  expect(logouts[0][1]).toMatchObject({ method: "POST", headers: { Authorization: "Bearer mine" } });
  expect(getToken()).toBeNull();
});
