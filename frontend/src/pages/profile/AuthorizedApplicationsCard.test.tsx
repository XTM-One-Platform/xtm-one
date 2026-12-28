// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { AuthorizedMcpClient } from "@/types";
import { AuthorizedApplicationsCard } from "./AuthorizedApplicationsCard";

const client = (overrides: Partial<AuthorizedMcpClient>): AuthorizedMcpClient => ({
  client_id: "mcp-1",
  client_name: "Cursor",
  client_host: null,
  redirect_hosts: ["localhost"],
  endpoints: ["user", "opencti"],
  authorized_at: "2026-12-01T10:00:00Z",
  last_used_at: "2026-12-27T10:00:00Z",
  ...overrides,
});

const CLAUDE = client({
  client_id: "https://claude.ai/oauth/client.json",
  client_name: "",
  client_host: "claude.ai",
  redirect_hosts: [],
  endpoints: null,
  last_used_at: "2026-12-20T10:00:00Z",
});

const state = vi.hoisted(() => ({ clients: [] as unknown[], isError: false, impersonating: false, end: vi.fn(), refetch: vi.fn() }));

vi.mock("@/hooks/api/useMcpClientAccessApi", () => ({
  useMcpClientAccess: () => ({ data: state.isError ? undefined : state.clients, isLoading: false, isError: state.isError, refetch: state.refetch }),
  useEndMcpClientAccess: () => ({ mutate: state.end, isPending: false }),
}));
vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isImpersonating: state.impersonating }),
}));

function renderCard(clients: AuthorizedMcpClient[]) {
  state.clients = clients;
  return renderWithProviders(
    <MemoryRouter>
      <AuthorizedApplicationsCard />
    </MemoryRouter>,
  );
}

afterEach(() => {
  state.isError = false;
  state.impersonating = false;
  state.end.mockReset();
  state.refetch.mockReset();
});

describe("AuthorizedApplicationsCard", () => {
  it("says who each application is, what it reaches and where the authorization went", () => {
    renderCard([CLAUDE, client({})]);
    const [cursor, claude] = screen.getAllByTestId("authorized-application-row");
    expect(within(cursor).getByText("Cursor")).toBeInTheDocument();
    expect(within(cursor).getByText("Registered itself, not verified")).toBeInTheDocument();
    expect(within(cursor).getByText("Your agents, OpenCTI")).toBeInTheDocument();
    expect(within(cursor).getByText("localhost")).toBeInTheDocument();
    // No declared name: the host stands for it. No endpoint named: every one.
    expect(within(claude).getByText("claude.ai")).toBeInTheDocument();
    expect(within(claude).getByText("Published by claude.ai")).toBeInTheDocument();
    expect(within(claude).getByText("Everything offered over MCP")).toBeInTheDocument();
    expect(within(claude).getByText("Not recorded")).toBeInTheDocument();
  });

  it("ends one application's access only once confirmed", async () => {
    renderCard([CLAUDE, client({})]);
    fireEvent.click(screen.getByRole("button", { name: "End the access of Cursor" }));
    const dialog = await screen.findByRole("dialog");
    expect(state.end).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "End access" }));
    await waitFor(() => expect(state.end).toHaveBeenCalledTimes(1));
    expect(state.end.mock.calls[0][0]).toBe("mcp-1");
  });

  it("ends nothing while impersonating", () => {
    state.impersonating = true;
    renderCard([client({})]);
    expect(screen.getByRole("button", { name: "End the access of Cursor" })).toBeDisabled();
  });

  it("tells an empty list from one that could not be read", () => {
    const { unmount } = renderCard([]);
    expect(screen.getByText("No application has an access you gave by signing in.")).toBeInTheDocument();
    unmount();
    state.isError = true;
    renderCard([]);
    expect(screen.getByText("Your authorized applications could not be loaded.")).toBeInTheDocument();
  });
});
