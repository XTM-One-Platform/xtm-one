// SPDX-License-Identifier: Apache-2.0

/**
 * The MCP clients section with its real hooks: a client is registered by hand
 * and its ID shown, a refused address is said in the form, a removal is
 * confirmed first.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders, testQueryClient } from "@/testing/providers";
import type { RegisteredMcpClient } from "@/types";
import { McpClientsSection } from "./McpClientsSection";
import { redirectUriAllowed } from "./RegisterMcpClientDialog";

const state = vi.hoisted(() => ({ isAdmin: true }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));
vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isAdmin: state.isAdmin }),
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const del = vi.mocked(api.delete);

const N8N: RegisteredMcpClient = {
  client_id: "xtm-client-1",
  client_name: "n8n",
  kind: "admin_registered",
  redirect_uris: ["https://n8n.example/callback"],
  created_at: "2026-12-27T10:00:00Z",
  last_authorization: { at: "2026-12-28T10:00:00Z", user_email: "ada@example.test" },
};
const EDITOR: RegisteredMcpClient = {
  client_id: "mcp-1",
  client_name: "Editor",
  kind: "self_registered",
  redirect_uris: ["http://localhost/callback"],
  created_at: "2026-12-20T10:00:00Z",
  last_authorization: null,
};

/** What the server holds. */
let held: RegisteredMcpClient[] = [];

const refusal = (status: number, message: string) => Object.assign(new Error(message), { status });

beforeEach(() => {
  state.isAdmin = true;
  held = [N8N, EDITOR];
  get.mockReset().mockImplementation(async () => [...held]);
  post.mockReset().mockImplementation(async (_path: string, body: unknown) => {
    const { name, redirect_uris } = body as { name: string; redirect_uris: string[] };
    const client = { ...N8N, client_id: "xtm-client-new", client_name: name, redirect_uris, last_authorization: null };
    held = [client, ...held];
    return client;
  });
  del.mockReset().mockImplementation(async (path: string) => {
    const id = new URLSearchParams(path.split("?")[1]).get("client_id");
    held = held.filter((client) => client.client_id !== id);
  });
});

function renderSection() {
  return renderWithProviders(
    <MemoryRouter>
      <McpClientsSection />
    </MemoryRouter>,
    { client: testQueryClient({ appMutationCache: true }) },
  );
}

const openDialog = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "Register a client" }));
  return within(await screen.findByRole("dialog"));
};

describe("McpClientsSection", () => {
  it("lists each client with who registered it and its last authorization", async () => {
    renderSection();
    const [n8n, editor] = await screen.findAllByTestId("mcp-client-row");
    expect(within(n8n).getByText("n8n")).toBeInTheDocument();
    expect(within(n8n).getByText("xtm-client-1")).toBeInTheDocument();
    expect(within(n8n).getByText("An administrator")).toBeInTheDocument();
    expect(within(editor).getByText("Itself, not verified")).toBeInTheDocument();
    expect(within(editor).getByText("None recorded")).toBeInTheDocument();
  });

  it("reads and shows nothing for someone who is not an administrator", () => {
    state.isAdmin = false;
    renderSection();
    expect(screen.queryByTestId("settings.mcp-clients")).toBeNull();
    expect(get).not.toHaveBeenCalled();
  });

  it("registers a client and shows the ID to paste, an address not yet entered included", async () => {
    renderSection();
    const dialog = await openDialog();
    fireEvent.change(dialog.getByLabelText(/^Name/), { target: { value: " Zapier " } });
    fireEvent.change(dialog.getByLabelText(/^Redirect URIs/), { target: { value: "https://zapier.example/callback" } });
    fireEvent.click(dialog.getByRole("button", { name: "Register" }));

    expect(await screen.findByTestId("registered-mcp-client-id")).toHaveTextContent("xtm-client-new");
    expect(post.mock.calls).toEqual([["/admin/mcp-clients", { name: "Zapier", redirect_uris: ["https://zapier.example/callback"] }]]);
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.getAllByTestId("mcp-client-row")).toHaveLength(3));
  });

  it("asks for what is missing and sends nothing", async () => {
    renderSection();
    const dialog = await openDialog();
    fireEvent.click(dialog.getByRole("button", { name: "Register" }));
    expect(await dialog.findByText("Enter a name.")).toBeInTheDocument();
    expect(dialog.getByText("Add at least one redirect URI.")).toBeInTheDocument();
    expect(dialog.getByLabelText(/^Name/)).toHaveAttribute("aria-invalid", "true");
    await waitFor(() => expect(dialog.getByLabelText(/^Name/)).toHaveFocus());
    expect(post).not.toHaveBeenCalled();
  });

  it("refuses an address that cannot receive an authorization as soon as it is entered", async () => {
    renderSection();
    const dialog = await openDialog();
    const field = dialog.getByLabelText(/^Redirect URIs/);
    fireEvent.change(field, { target: { value: "http://app.example/callback" } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(await dialog.findByText(/^Use an https address/)).toBeInTheDocument();
    expect(field).toHaveAttribute("aria-invalid", "true");
  });

  it("keeps the form with the server's reason when it refuses", async () => {
    post.mockRejectedValueOnce(refusal(400, "the server's reason"));
    renderSection();
    const dialog = await openDialog();
    fireEvent.change(dialog.getByLabelText(/^Name/), { target: { value: "Zapier" } });
    fireEvent.change(dialog.getByLabelText(/^Redirect URIs/), { target: { value: "https://zapier.example/callback" } });
    fireEvent.click(dialog.getByRole("button", { name: "Register" }));
    expect(await dialog.findByRole("alert")).toHaveTextContent("the server's reason");
    expect(dialog.getByLabelText(/^Name/)).toHaveValue("Zapier");
  });

  it("removes a client once confirmed, and moves focus to the row that took its place", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "Remove n8n" }));
    const dialog = await screen.findByRole("dialog");
    expect(del).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    expect(await screen.findByText("MCP client removed")).toBeInTheDocument();
    expect(del.mock.calls).toEqual([["/admin/mcp-clients?client_id=xtm-client-1"]]);
    await waitFor(() => expect(screen.getByRole("button", { name: "Remove Editor" })).toHaveFocus());
  });

  it("says a client was already removed", async () => {
    del.mockRejectedValueOnce(refusal(404, "gone"));
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "Remove n8n" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove" }));
    expect(await screen.findByText("This MCP client was already removed")).toBeInTheDocument();
  });
});

describe("redirectUriAllowed", () => {
  it.each([
    ["https://app.example/callback", true],
    ["http://localhost/callback", true],
    ["http://127.0.0.1:8080/callback", true],
    ["http://[::1]/callback", true],
    ["http://app.example/callback", false],
    ["https://app.example/callback#part", false],
    ["ftp://localhost/callback", false],
    ["app.example/callback", false],
    ["https://", false],
  ])("%s: %s", (uri, allowed) => {
    expect(redirectUriAllowed(uri)).toBe(allowed);
  });
});
