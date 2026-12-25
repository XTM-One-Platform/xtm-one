// "Transfer fleet": the new owner is found in the user directory, the agents
// that move (home members the fleet's owner owns) are previewed for sharing
// first, they move with the fleet by default, and a refusal says why. What the
// transfer would stop is read and named before Transfer opens.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { Fleet, FleetTransferImpact } from "@/hooks/api/useFleetApi";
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
  impact: null,
};

const NO_LOSS: FleetTransferImpact = {
  workspace: null,
  integrations: [],
  handovers: [],
  automations: [],
  open_work_items: 0,
  shared_states: 0,
  recent_runs: 0,
  quota: null,
};

/** What the check of the transfer answers: nothing written, the fleet still Alice's. */
function checked(impact: Partial<FleetTransferImpact> | null) {
  return { ...TRANSFERRED, fleet, transferred: false, impact: impact && { ...NO_LOSS, ...impact } };
}

const isCheck = (body: unknown) => (body as { check_only?: boolean }).check_only === true;

/** The transfers really asked for, the checks left out. */
const transfersSent = () => post.mock.calls.filter(([path, body]) => path === "/fleets/f1/transfer" && !isCheck(body));

/** The Transfer button, once the check has answered. */
async function clickTransfer(user: ReturnType<typeof userEvent.setup>) {
  const button = screen.getByRole("button", { name: "Transfer" });
  await waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
  await user.click(button);
}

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

/** The exposure preview answers nothing to confirm; the check answers `check`, the transfer `transfer`. */
function answerTransfer(transfer: () => Promise<unknown>, check: () => Promise<unknown> = async () => checked({})) {
  post.mockImplementation(async (path: string, body?: unknown) => {
    if (path === "/exposure/preview") return { items: [], requires_confirmation: false, truncated: false };
    if (isCheck(body)) return check();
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
    await clickTransfer(user);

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
    await clickTransfer(user);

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
    await clickTransfer(user);

    expect(await screen.findByText(/could not be loaded, so the ones that move cannot be checked/)).toBeTruthy();
    expect(transfersSent()).toHaveLength(0);

    // Without the agents, nothing needs previewing: the fleet alone moves.
    await user.click(screen.getByRole("switch", { name: "Transfer its agents too" }));
    await clickTransfer(user);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/fleets/f1/transfer", { user_id: "bob", keep_access: false, include_agents: false }),
    );
  });

  it("names everything the transfer would stop before it is made, and waits for that answer", async () => {
    const user = userEvent.setup();
    let answer: (value: unknown) => void = () => undefined;
    const names = Array.from({ length: 12 }, (_, i) => `Mailbox ${i + 1}`);
    answerTransfer(async () => TRANSFERRED, () => new Promise((resolve) => (answer = resolve)));
    open();
    expect(screen.queryByRole("region", { name: "What stops working" })).toBeNull();
    await pickBob(user);

    const section = within(await screen.findByRole("region", { name: "What stops working" }));
    expect(section.getByText("Checking what the transfer would stop...")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Transfer" }).hasAttribute("disabled")).toBe(true);

    answer(
      checked({
        workspace: "Office room",
        integrations: names.map((name) => ({ id: name, name, provider: "microsoft", agents: ["Lead", "Writer"] })),
        handovers: [{ from_agent: "Lead", to_agent: null }],
        automations: [
          { agent: "Lead", automation: "On a new email", reason: "integration" },
          { agent: "Lead", automation: "On any run", reason: "administrator_scope" },
        ],
        open_work_items: 1,
        shared_states: 3,
        recent_runs: 12345,
        quota: { limit: 1000, used: 40, period: "2026-02", shared_pool: false },
      }),
    );
    expect(await section.findByText('The new owner cannot open the workspace "Office room".')).toBeTruthy();
    expect(section.getByText("12 integrations can no longer be used")).toBeTruthy();
    for (const name of names) expect(section.getByText(name)).toBeTruthy();
    expect(section.getAllByText("Used by Lead and Writer")).toHaveLength(12);
    expect(section.getByText("From Lead to an agent you cannot open")).toBeTruthy();
    expect(section.getByText("Lead: the integration it listens to can no longer be used.")).toBeTruthy();
    expect(section.getByText("Lead: only an administrator's automation hears every event.")).toBeTruthy();
    expect(section.getByText(/^1 open work item stays with the former owner/)).toBeTruthy();
    expect(section.getByText(/^3 shared state entries stay with the former owner/)).toBeTruthy();
    expect(section.getByText("12.3K").getAttribute("title")).toBe("12,345");
    expect(section.getByText("New owner's agentic quota, this month")).toBeTruthy();
    expect(section.getByText("40 used of 1K")).toBeTruthy();
    // Read only: nothing was transferred.
    expect(transfersSent()).toHaveLength(0);
  });

  it("checks again when the agents stay, and on demand", async () => {
    const user = userEvent.setup();
    answerTransfer(async () => TRANSFERRED);
    open();
    await pickBob(user);
    expect(await screen.findByText("Nothing stops working.")).toBeTruthy();
    await user.click(screen.getByRole("switch", { name: "Transfer its agents too" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/fleets/f1/transfer", { user_id: "bob", include_agents: false, check_only: true }),
    );
    const checks = () => post.mock.calls.filter(([, body]) => isCheck(body)).length;
    const before = checks();
    await user.click(await screen.findByRole("button", { name: "Check again" }));
    await waitFor(() => expect(checks()).toBe(before + 1));
  });

  it("holds the transfer back when the check is refused, not when it could not be read", async () => {
    const user = userEvent.setup();
    let status = 422;
    answerTransfer(async () => TRANSFERRED, async () => {
      throw Object.assign(new Error("Not possible"), { status });
    });
    open();
    await pickBob(user);
    expect(await screen.findByText("That person cannot own it.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Transfer" }).hasAttribute("disabled")).toBe(true);

    status = 500;
    await user.click(screen.getByRole("button", { name: "Check again" }));
    expect(await screen.findByText("What the transfer stops could not be checked.")).toBeTruthy();
    await clickTransfer(user);
    await waitFor(() => expect(transfersSent()).toHaveLength(1));
  });
});
