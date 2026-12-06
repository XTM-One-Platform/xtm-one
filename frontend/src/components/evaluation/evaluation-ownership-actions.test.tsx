// The Share and Transfer buttons of an evaluation, a dataset and a training
// job: Transfer only where the server serves `can_transfer`, and a share sends
// the sharing fields alone to the entity's own update route.

import { describe, expect, it, vi, beforeEach } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { EvaluationOwnershipActions, type EvaluationModuleEntity } from "./evaluation-ownership-actions";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

vi.mock("@/hooks/useAuth", () => ({
  useAuth: () => ({ user: { id: "u-1", role: "admin" }, isAdmin: true }),
}));

vi.mock("@/hooks/useAiDisabled", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAiDisabled")>()),
  useAiActionDisabled: () => false,
}));

function entity(overrides: Partial<EvaluationModuleEntity> = {}): EvaluationModuleEntity {
  return {
    id: "ds-1",
    name: "Phishing",
    user_id: "u-1",
    is_company_managed: false,
    shared_group_ids: null,
    can_manage: true,
    can_transfer: true,
    ...overrides,
  };
}

beforeEach(() => {
  vi.mocked(api.get).mockResolvedValue([]);
  vi.mocked(api.put).mockResolvedValue({});
  vi.mocked(api.patch).mockResolvedValue({});
});

describe("EvaluationOwnershipActions", () => {
  it("offers Transfer only where the server serves can_transfer", () => {
    const { unmount } = renderWithProviders(<EvaluationOwnershipActions kind="dataset" entity={entity({ can_transfer: false })} />);
    expect(screen.getByTestId("dataset.share.open")).toBeTruthy();
    expect(screen.queryByTestId("dataset.transfer.open")).toBeNull();
    unmount();
    renderWithProviders(<EvaluationOwnershipActions kind="dataset" entity={entity()} />);
    expect(screen.getByTestId("dataset.transfer.open")).toBeTruthy();
  });

  it("makes a dataset company-managed with the sharing fields alone", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationOwnershipActions kind="dataset" entity={entity()} />);
    await user.click(screen.getByTestId("dataset.share.open"));
    await user.click(await screen.findByRole("switch", { name: "Company-managed dataset" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.put).toHaveBeenCalledTimes(1);
    const [path, body] = vi.mocked(api.put).mock.calls[0];
    expect(path).toBe("/datasets/ds-1");
    expect(body).toMatchObject({ is_company_managed: true });
    expect(body).not.toHaveProperty("name");
  });

  it("says lists, not access, in a module every administrator opens", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationOwnershipActions kind="dataset" entity={entity()} />);
    await user.click(screen.getByTestId("dataset.share.open"));
    expect(await screen.findByText("In every administrator's lists.")).toBeTruthy();
    expect(screen.getByText("Every administrator, and no one else. Sharing only decides whose lists show it.")).toBeTruthy();
    expect(screen.queryByText("Visible to everyone in the company. Only admins can edit.")).toBeNull();
    await user.keyboard("{Escape}");

    await user.click(screen.getByTestId("dataset.transfer.open"));
    expect(await screen.findByText("Search by name or email, two letters at least. Only an administrator can own it.")).toBeTruthy();
    expect(screen.getByText("It stays in your lists after the transfer.")).toBeTruthy();
    expect(screen.queryByText("You can still edit it after the transfer, without its chats.")).toBeNull();
  });

  it("shares a training job through its PATCH", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationOwnershipActions kind="training_job" entity={entity({ id: "job-1" })} />);
    await user.click(screen.getByTestId("training_job.share.open"));
    await user.click(await screen.findByRole("switch", { name: "Company-managed training job" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.patch).toHaveBeenCalledWith("/evaluation-training/jobs/job-1", expect.objectContaining({ is_company_managed: true }));
    expect(api.put).not.toHaveBeenCalled();
  });
});
