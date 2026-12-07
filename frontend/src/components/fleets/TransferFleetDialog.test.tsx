// "Transfer fleet": the new owner is found in the user directory, the agents
// that move (home members the fleet's owner owns) are previewed for sharing
// first, they move with the fleet by default, and a refusal says why.
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { Fleet } from "@/hooks/api/useFleetApi";
import { api } from "@/lib/api";
import { renderWithProviders as render } from "@/testing/providers";

import { TransferFleetDialog } from "./TransferFleetDialog";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: "alice" }, isAdmin: false }) }));

/** Radix positions the panel with floating-ui, which happy-dom does not lay out. */
beforeAll(() => {
  if (!("ResizeObserver" in globalThis)) {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
  }
  if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = vi.fn();
});

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const fleet = { id: "f1", name: "Office", slug: "office", user_id: "alice" } as unknown as Fleet;

function open() {
  render(
    <MemoryRouter>
      <TransferFleetDialog fleet={fleet} open onOpenChange={vi.fn()} />
    </MemoryRouter>,
  );
}

async function pickBob(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("combobox", { name: "New owner" }));
  await user.keyboard("bo");
  await user.click(await screen.findByRole("option", { name: /Bob Martin/ }));
}

const TRANSFERRED = {
  fleet: { ...fleet, owner_name: "Bob Martin" },
  transferred: true,
  agents_transferred: ["Lead"],
  agents_kept: ["Guest"],
  warnings: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/users/directory")) return [{ id: "bob", full_name: "Bob Martin", email: "bob@example.com" }];
    if (path === "/fleets/f1/members") {
      return [
        { id: "m1", role: "member", agent_id: "lead" },
        { id: "m2", role: "member", agent_id: "guest" },
        { id: "m3", role: "connected", agent_id: "partner" },
      ];
    }
    if (path.startsWith("/agents")) {
      return [
        { id: "lead", user_id: "alice", is_company_managed: false },
        { id: "guest", user_id: "carol", is_company_managed: false },
        { id: "partner", user_id: "alice", is_company_managed: false },
      ];
    }
    return [];
  });
});

/** The exposure preview answers nothing to confirm; the transfer answers `transfer`. */
function answerTransfer(transfer: () => Promise<unknown>) {
  post.mockImplementation(async (path: string) => {
    if (path === "/exposure/preview") return { items: [], requires_confirmation: false, truncated: false };
    return transfer();
  });
}

describe("TransferFleetDialog", () => {
  it("transfers to the person picked, the member agents with it", async () => {
    const user = userEvent.setup();
    answerTransfer(async () => TRANSFERRED);
    open();
    expect(screen.getByRole("button", { name: "Transfer" }).hasAttribute("disabled")).toBe(true);

    await pickBob(user);
    await user.click(screen.getByRole("button", { name: "Transfer" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/fleets/f1/transfer", { user_id: "bob", keep_access: false, include_agents: true }),
    );
    expect(get).toHaveBeenCalledWith("/users/directory?q=bo");
    // Only the home member Alice owns is previewed: not Carol's, not a connected agent.
    const previews = post.mock.calls.filter(([path]) => path === "/exposure/preview");
    expect(previews).toHaveLength(1);
    expect(previews[0][1]).toMatchObject({ entity_type: "agent", entity_id: "lead", change: { new_owner_id: "bob" } });
  });

  it("says why a transfer was refused", async () => {
    const user = userEvent.setup();
    answerTransfer(async () => {
      throw Object.assign(new Error("Only the owner or an admin can transfer this entity"), { status: 403 });
    });
    open();
    await pickBob(user);
    await user.click(screen.getByRole("switch", { name: "Keep edit access" }));
    await user.click(screen.getByRole("button", { name: "Transfer" }));

    expect(await screen.findByText("You are not allowed to transfer this fleet.")).toBeTruthy();
    expect(post).toHaveBeenCalledWith("/fleets/f1/transfer", { user_id: "bob", keep_access: true, include_agents: true });
  });

  it("never moves the agents unpreviewed when the fleet's members could not be loaded", async () => {
    const user = userEvent.setup();
    const answer = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) => {
      if (path === "/fleets/f1/members") throw Object.assign(new Error("Not allowed"), { status: 403 });
      return answer(path);
    });
    answerTransfer(async () => TRANSFERRED);
    open();
    await pickBob(user);
    await waitFor(() => expect(get).toHaveBeenCalledWith("/fleets/f1/members"));
    await user.click(screen.getByRole("button", { name: "Transfer" }));

    expect(await screen.findByText(/could not be loaded, so the ones that move cannot be checked/)).toBeTruthy();
    expect(post).not.toHaveBeenCalledWith("/fleets/f1/transfer", expect.anything());

    // Without the agents, nothing needs previewing: the fleet alone moves.
    await user.click(screen.getByRole("switch", { name: "Transfer its agents too" }));
    await user.click(screen.getByRole("button", { name: "Transfer" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/fleets/f1/transfer", { user_id: "bob", keep_access: false, include_agents: false }),
    );
  });
});
