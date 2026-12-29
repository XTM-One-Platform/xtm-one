// SPDX-License-Identifier: Apache-2.0

/**
 * The card with its real hooks, under the app's own query policy and mutation
 * cache (`main.tsx`): a read that fails stays in the card, and a refused end is
 * said once, in the reader's language.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { ErrorBoundary } from "@/components/ui/error-boundary";
import { api } from "@/lib/api";
import { throwQueryError } from "@/lib/query-outage-policy";
import { renderWithProviders, testQueryClient } from "@/testing/providers";
import type { AuthorizedMcpClient } from "@/types";
import { AuthorizedApplicationsCard } from "./AuthorizedApplicationsCard";

const client = (overrides: Partial<AuthorizedMcpClient>): AuthorizedMcpClient => ({
  client_id: "mcp-1",
  client_name: "Cursor",
  client_host: null,
  registered_by_administrator: false,
  redirect_hosts: ["localhost"],
  endpoints: ["user", "opencti"],
  authorized_at: "2026-12-01T10:00:00Z",
  last_used_at: "2026-12-27T10:00:00Z",
  ...overrides,
});

const CURSOR = client({});
const CODE = client({ client_id: "mcp-2", client_name: "Visual Studio Code", last_used_at: "2026-12-26T10:00:00Z" });
const CLAUDE = client({
  client_id: "https://claude.ai/oauth/client.json",
  client_name: "",
  client_host: "claude.ai",
  redirect_hosts: [],
  endpoints: null,
  last_used_at: "2026-12-20T10:00:00Z",
});

const state = vi.hoisted(() => ({ impersonating: false }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), delete: vi.fn() },
}));
vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isImpersonating: state.impersonating }),
}));

const get = vi.mocked(api.get);
const del = vi.mocked(api.delete);

/** What the server holds: a read answers it, an end takes the client off it. */
let held: AuthorizedMcpClient[] = [];

const refusal = (status: number, message: string) => Object.assign(new Error(message), { status });

beforeEach(() => {
  state.impersonating = false;
  get.mockReset().mockImplementation(async () => [...held]);
  del.mockReset().mockImplementation(async (path: string) => {
    const id = new URLSearchParams(path.split("?")[1]).get("client_id");
    held = held.filter((entry) => entry.client_id !== id);
  });
});

function renderCard(clients: AuthorizedMcpClient[], locale = "en") {
  held = clients;
  const queryClient = testQueryClient({ appMutationCache: true });
  queryClient.setDefaultOptions({ queries: { retry: false, throwOnError: throwQueryError } });
  return renderWithProviders(
    <MemoryRouter>
      <ErrorBoundary fallback={<p>page replaced</p>}>
        <AuthorizedApplicationsCard />
      </ErrorBoundary>
    </MemoryRouter>,
    { client: queryClient, locale },
  );
}

const endButton = (name: string) => screen.findByRole("button", { name: `End the access of ${name}` });

async function endAccessOf(name: string) {
  fireEvent.click(await endButton(name));
  fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "End access" }));
}

describe("AuthorizedApplicationsCard", () => {
  it("says who each application is, what it reaches and where the authorization went", async () => {
    renderCard([CLAUDE, CURSOR]);
    const [cursor, claude] = await screen.findAllByTestId("authorized-application-row");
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

  it("says an administrator registered an application", async () => {
    renderCard([client({ client_id: "xtm-client-1", registered_by_administrator: true })]);
    expect(await screen.findByText("Registered by an administrator")).toBeInTheDocument();
    expect(screen.queryByText("Registered itself, not verified")).toBeNull();
  });

  it("ends one application's access only once confirmed", async () => {
    renderCard([CLAUDE, CURSOR]);
    fireEvent.click(await endButton("claude.ai"));
    const dialog = await screen.findByRole("dialog");
    expect(del).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "End access" }));
    expect(await screen.findByText("Access ended")).toBeInTheDocument();
    expect(del.mock.calls).toEqual([[`/mcp-client-access?client_id=${encodeURIComponent(CLAUDE.client_id)}`]]);
    expect(screen.queryByText("claude.ai")).toBeNull();
  });

  it("ends nothing while impersonating", async () => {
    state.impersonating = true;
    renderCard([CURSOR]);
    expect(await endButton("Cursor")).toBeDisabled();
  });

  it("says an empty list is empty", async () => {
    renderCard([]);
    expect(await screen.findByText("No application has an access you gave by signing in.")).toBeInTheDocument();
  });
});

describe("a list that cannot be read", () => {
  it("is said in the card, with a retry that reads it again", async () => {
    get.mockRejectedValueOnce(refusal(500, "boom"));
    renderCard([CURSOR]);
    expect(await screen.findByText("Your authorized applications could not be loaded.")).toBeInTheDocument();
    expect(screen.queryByText("page replaced")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await endButton("Cursor")).toBeInTheDocument();
  });

  it("never replaces the page when the read after an end fails", async () => {
    renderCard([CURSOR, CODE]);
    await endButton("Cursor");
    get.mockRejectedValueOnce(refusal(500, "boom"));
    await endAccessOf("Cursor");
    expect(await screen.findByText("Access ended")).toBeInTheDocument();
    expect(screen.queryByText("page replaced")).toBeNull();
    expect(screen.getByText("Authorized applications")).toBeInTheDocument();
  });
});

describe("focus after an access ended", () => {
  it("goes to the row that took its place", async () => {
    renderCard([CURSOR, CODE, CLAUDE]);
    await endAccessOf("Visual Studio Code");
    await waitFor(() => expect(screen.getByRole("button", { name: "End the access of claude.ai" })).toHaveFocus());
  });

  it("goes to the previous row when the last one left", async () => {
    renderCard([CURSOR, CODE, CLAUDE]);
    await endAccessOf("claude.ai");
    await waitFor(() => expect(screen.getByRole("button", { name: "End the access of Visual Studio Code" })).toHaveFocus());
  });

  it("stays in the card when no row is left", async () => {
    renderCard([CURSOR]);
    await endAccessOf("Cursor");
    await screen.findByText("No application has an access you gave by signing in.");
    await waitFor(() => expect(screen.getByTestId("profile.authorized-applications")).toContainElement(document.activeElement as HTMLElement));
  });

  it("comes back to the row whose access could not be ended", async () => {
    del.mockRejectedValueOnce(refusal(500, "boom"));
    renderCard([CURSOR, CODE]);
    await endAccessOf("Cursor");
    await waitFor(() => expect(screen.getByRole("button", { name: "End the access of Cursor" })).toHaveFocus());
  });
});

describe("an end the server refuses", () => {
  const SAID = {
    en: ["This access had already ended", "The access could not be ended. Try again."],
    fr: ["Cet accès était déjà terminé", "Impossible de mettre fin à l'accès. Réessayez."],
    es: ["Este acceso ya había finalizado", "No se pudo finalizar el acceso. Inténtelo de nuevo."],
    ja: ["このアクセスはすでに終了しています", "アクセスを終了できませんでした。もう一度お試しください。"],
  };
  const CASES = Object.entries(SAID).flatMap(([locale, [gone, failed]]) => [
    [locale, 404, gone] as const,
    [locale, 500, failed] as const,
  ]);

  it.each(CASES)("is said once, in %s, for a %i", async (locale, status, said) => {
    del.mockRejectedValueOnce(refusal(status, "server words"));
    renderCard([CURSOR], locale);
    const row = await screen.findByTestId("authorized-application-row");
    fireEvent.click(within(row).getByRole("button"));
    const buttons = within(await screen.findByRole("dialog")).getAllByRole("button");
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByText(said)).toBeInTheDocument();
    expect(screen.queryByText("server words")).toBeNull();
  });
});
