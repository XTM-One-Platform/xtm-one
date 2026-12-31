// #7507: an administrator chooses who external work on an exposed
// company-managed agent runs as. Nobody is picked beforehand, the effect is
// said before saving, and the modules that refuse the user are named.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import type { A2AExposureStatus } from "@/hooks/api/useA2AApi";
import { api } from "@/lib/api";
import { renderWithProviders, testQueryClient } from "@/testing/providers";
import type { UserListItem } from "@/types";
import { A2ARunAs } from "./A2ARunAs";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const ai = vi.hoisted(() => ({ off: false }));
vi.mock("@/hooks/useAiDisabled", () => ({
  useAiActionDisabled: () => ai.off,
  useAiDisabledReason: () => (ai.off ? "AI is off" : null),
}));

const get = vi.mocked(api.get);
const put = vi.mocked(api.put);
const AGENT = "agent-1";
const NONE = { without_account: [], not_connected: [], blocking: [] };

const USERS = [
  { id: "seed", full_name: "Seed Admin", email: "seed@example.com", is_active: true },
  { id: "reader", full_name: "Partner Reader", email: "reader@example.com", is_active: true },
  { id: "gone", full_name: "Former Person", email: "gone@example.com", is_active: false },
] as unknown as UserListItem[];

const EXPOSURE: A2AExposureStatus = { exposed: true, run_as_user_id: "seed", can_choose_run_as: true };

/** The modules answer per user: `modules` for the one in force, `candidate` for the one being chosen. */
function answers(modules: object, candidate: object = NONE) {
  get.mockImplementation(async (url: string) => (url.includes("user_id=") ? candidate : modules));
}

function show(exposure: A2AExposureStatus = EXPOSURE, client = testQueryClient()) {
  renderWithProviders(<A2ARunAs agentId={AGENT} exposure={exposure} users={USERS} />, client);
}

async function pickReader() {
  fireEvent.click(screen.getByTestId("a2a-run-as-change"));
  const dialog = await screen.findByTestId("a2a-run-as-dialog");
  fireEvent.click(within(dialog).getByRole("combobox", { name: "Run external work as" }));
  fireEvent.click(await screen.findByRole("option", { name: /Partner Reader/ }));
  return dialog;
}

describe("A2ARunAs", () => {
  beforeEach(() => {
    get.mockReset();
    put.mockReset();
    ai.off = false;
    answers(NONE);
  });

  it("names the modules that refuse the user in force", async () => {
    answers({ without_account: ["OpenAEV"], not_connected: ["OpenCRQ"], blocking: ["OpenCRQ"] });
    show();
    expect(await screen.findByText("No account in OpenAEV for this user: partner tasks get nothing from there.")).toBeInTheDocument();
    expect(screen.getByText("OpenCRQ not connected for this user: partner tasks get nothing from it.")).toBeInTheDocument();
  });

  it("keeps the identity on screen when the modules cannot be read", async () => {
    get.mockRejectedValue(new Error("502"));
    show();
    expect(await screen.findByText("This user's access to the modules could not be checked.")).toBeInTheDocument();
    expect(screen.getByText(/External work runs as Seed Admin/)).toBeInTheDocument();
  });

  it("never calls a chosen user the owner to a reader who cannot see their name", () => {
    renderWithProviders(
      <A2ARunAs agentId={AGENT} exposure={{ exposed: true, run_as_user_id: "reader", run_as_chosen: true }} />,
    );
    expect(
      screen.getByText("External work runs as a user an administrator chose: partners see exactly what that user sees."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/this agent's owner/)).toBeNull();
  });

  it("says that a deactivated user keeps partners out, and what to do about it", () => {
    show({ ...EXPOSURE, run_as_user_id: "gone", run_as_chosen: true, run_as_inactive: true });
    expect(screen.getByText("External work runs as Former Person (gone@example.com).")).toBeInTheDocument();
    expect(
      screen.getByText("This user is deactivated: partners cannot reach this agent. Choose another user."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/partners see exactly/)).toBeNull();
    // No task runs as this user, so the modules are not asked.
    expect(get).not.toHaveBeenCalled();
  });

  it("asks nothing of a reader who may not choose when the owner is deactivated", () => {
    renderWithProviders(
      <A2ARunAs agentId={AGENT} exposure={{ exposed: true, run_as_user_id: "gone", run_as_inactive: true }} />,
    );
    expect(screen.getByText("External work runs as this agent's owner.")).toBeInTheDocument();
    expect(screen.getByText("This user is deactivated: partners cannot reach this agent.")).toBeInTheDocument();
  });

  it("names several missing modules in the plural", async () => {
    answers({ without_account: [], not_connected: ["OpenCTI", "OpenCRQ"], blocking: [] });
    show();
    expect(
      await screen.findByText("OpenCTI and OpenCRQ not connected for this user: partner tasks get nothing from them."),
    ).toBeInTheDocument();
  });

  it("offers no change to a reader who may not choose", () => {
    show({ ...EXPOSURE, can_choose_run_as: false });
    expect(screen.queryByTestId("a2a-run-as-change")).toBeNull();
  });

  it("picks nobody beforehand and lists active users only", async () => {
    show();
    fireEvent.click(screen.getByTestId("a2a-run-as-change"));
    const dialog = await screen.findByTestId("a2a-run-as-dialog");
    expect(screen.getByTestId("a2a-run-as-save")).toBeDisabled();
    expect(screen.queryByTestId("a2a-run-as-effects")).toBeNull();
    fireEvent.click(within(dialog).getByRole("combobox", { name: "Run external work as" }));
    expect(await screen.findByRole("option", { name: /Partner Reader/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Former Person/ })).toBeNull();
  });

  it("says what partners will see, then saves and caches the answer", async () => {
    const answer = { ...EXPOSURE, run_as_user_id: "reader", partner_owner_reads: false };
    put.mockResolvedValue(answer);
    const client = testQueryClient();
    show({ ...EXPOSURE, partner_owner_reads: true }, client);
    await pickReader();

    expect(
      screen.getByText("Partners will see exactly what Partner Reader (reader@example.com) sees, personal and group-shared data included."),
    ).toBeInTheDocument();
    expect(screen.getByText(/will be switched off/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("a2a-run-as-save")).toBeEnabled());
    fireEvent.click(screen.getByTestId("a2a-run-as-save"));

    await waitFor(() => expect(put).toHaveBeenCalledWith(`/agents/${AGENT}/a2a/run-as`, { user_id: "reader" }));
    await waitFor(() => expect(client.getQueryData(["a2a-exposure", AGENT])).toEqual(answer));
    await waitFor(() => expect(screen.queryByTestId("a2a-run-as-dialog")).toBeNull());
  });

  it("refuses a user without a module the agent needs, on the field", async () => {
    answers(NONE, { without_account: [], not_connected: ["OpenCTI"], blocking: ["OpenCTI"] });
    show();
    const dialog = await pickReader();
    expect(
      await within(dialog).findByText("OpenCTI not connected for this user. Connect it for this user, or choose another one."),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole("combobox", { name: "Run external work as" })).toHaveAttribute("aria-invalid", "true");
    expect(within(dialog).queryByTestId("a2a-run-as-modules")).toBeNull();
    expect(screen.getByTestId("a2a-run-as-save")).toBeDisabled();
  });

  it("does not save once AI went off with the dialog open", async () => {
    show();
    await pickReader();
    await waitFor(() => expect(screen.getByTestId("a2a-run-as-save")).toBeEnabled());
    ai.off = true;
    fireEvent.click(screen.getByRole("combobox", { name: "Run external work as" }));
    fireEvent.click(await screen.findByRole("option", { name: /Seed Admin/ }));
    fireEvent.click(screen.getByRole("combobox", { name: "Run external work as" }));
    fireEvent.click(await screen.findByRole("option", { name: /Partner Reader/ }));
    await waitFor(() => expect(screen.queryByText("Checking this user's access to the modules...")).toBeNull());
    expect(screen.getByTestId("a2a-run-as-save")).toBeDisabled();
    fireEvent.click(screen.getByTestId("a2a-run-as-save"));
    expect(put).not.toHaveBeenCalled();
  });

  it("shows the server's refusal in the dialog and keeps it open", async () => {
    put.mockRejectedValue(new Error("422 the user is not active"));
    show();
    await pickReader();
    await waitFor(() => expect(screen.getByTestId("a2a-run-as-save")).toBeEnabled());
    fireEvent.click(screen.getByTestId("a2a-run-as-save"));
    expect(await screen.findByText("The user could not be changed")).toBeInTheDocument();
    expect(screen.getByText("422 the user is not active")).toBeInTheDocument();
  });

  it("says a chosen user was reset by a new exposure", () => {
    show({ ...EXPOSURE, run_as_reset_from_user_id: "reader" });
    expect(
      screen.getByText(
        "The chosen user, Partner Reader (reader@example.com), was reset when this agent was exposed again. Choose who external work runs as.",
      ),
    ).toBeInTheDocument();
  });
});
