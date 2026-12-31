// The "Stale and removed assets" card of CTEM > Inventory > Configuration (#7459).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { AssetRetentionCard } from "./AssetRetentionCard";

const state = vi.hoisted(() => ({
  isAdmin: true,
  profile: {} as Record<string, unknown>,
  preview: { stale: 3, to_remove: 2, kept: { typed: 1 }, complete: true } as Record<string, unknown> | undefined,
  isError: false,
  asked: [] as unknown[][],
  save: vi.fn(),
}));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: state.isAdmin }) }));
vi.mock("@/hooks/useDebounce", () => ({ useDebounce: (value: unknown) => value }));
vi.mock("@/hooks/api/useOrganizationContextApi", () => ({
  useOrganizationContext: () => ({ data: { profile: state.profile, revision: 4 } }),
  usePatchOrganizationContext: () => ({ isPending: false, mutate: state.save }),
}));
vi.mock("@/hooks/api/useInventoryApi", () => ({
  useAssetRetentionPreview: (...ages: unknown[]) => {
    state.asked.push(ages);
    return { data: state.preview, isError: state.isError };
  },
}));

const edit = () => fireEvent.click(screen.getByTestId("ctem-inventory.retention.edit"));
const type = (label: RegExp, value: string) => fireEvent.change(screen.getByRole("textbox", { name: label }), { target: { value } });
const saveButton = () => screen.getByRole<HTMLButtonElement>("button", { name: /^Save/ });

describe("AssetRetentionCard (#7459)", () => {
  beforeEach(() => {
    state.isAdmin = true;
    state.profile = {};
    state.preview = { stale: 3, to_remove: 2, kept: { typed: 1 }, complete: true };
    state.isError = false;
    state.asked = [];
    state.save.mockReset();
  });

  it("shows the defaults and what they do to the inventory", () => {
    renderWithProviders(<AssetRetentionCard />);
    expect(screen.getByText("30 days unseen")).toBeTruthy();
    expect(screen.getByText("90 days unseen")).toBeTruthy();
    const preview = screen.getByTestId("ctem-inventory.retention.preview").textContent;
    expect(preview).toContain("3 assets are stale today.");
    expect(preview).toContain("2 assets would be removed at the next daily check.");
    expect(preview).toContain("1 asset unseen for as long stays");
    expect(state.asked[state.asked.length - 1]).toEqual([30, 90]);
  });

  it("is read-only for a reader, and says Never when removal is off", () => {
    state.isAdmin = false;
    state.profile = { asset_retention: { enabled: false, remove_after_days: 90 } };
    renderWithProviders(<AssetRetentionCard />);
    expect(screen.queryByTestId("ctem-inventory.retention.edit")).toBeNull();
    expect(screen.getByText("Never")).toBeTruthy();
    expect(screen.getByTestId("ctem-inventory.retention.preview").textContent).not.toContain("would be removed");
  });

  it("says a count that was stopped is a lower bound, and a count that failed", () => {
    state.preview = { stale: 0, to_remove: 200, kept: {}, complete: false };
    const { unmount } = renderWithProviders(<AssetRetentionCard />);
    expect(screen.getByText("At least 200 assets would be removed at the next daily check.")).toBeTruthy();
    unmount();
    state.isError = true;
    renderWithProviders(<AssetRetentionCard />);
    expect(screen.getByText("The assets concerned could not be counted.")).toBeTruthy();
  });

  it("previews the ages typed, and saves both with the rest of the surface settings kept", () => {
    state.profile = { attack_surface: { enabled: true, integration: "int-1", integrations: [], cadence_hours: 12, stale_after_days: 30 } };
    renderWithProviders(<AssetRetentionCard />);
    edit();
    expect(saveButton().disabled).toBe(true);
    type(/Stale after/, "45");
    type(/Removed after/, "120");
    expect(state.asked[state.asked.length - 1]).toEqual([45, 120]);
    const preview = screen.getByTestId("ctem-inventory.retention.preview").textContent;
    expect(preview).toContain("2 assets will be removed within minutes of saving.");
    expect(preview).not.toContain("daily check");
    fireEvent.click(saveButton());
    expect(state.save.mock.calls[0][0]).toEqual({
      fields: {
        attack_surface: { enabled: true, integration: "int-1", integrations: [], cadence_hours: 12, stale_after_days: 45 },
        asset_retention: { enabled: true, remove_after_days: 120 },
      },
      revision: 4,
    });
  });

  it("says a removal starts within minutes of the save: a lower bound, none, and the toast", () => {
    state.preview = { stale: 0, to_remove: 200, kept: {}, complete: false };
    const { unmount } = renderWithProviders(<AssetRetentionCard />);
    edit();
    expect(screen.getByText("At least 200 assets would be removed at the next daily check.")).toBeTruthy();
    type(/Removed after/, "120");
    expect(screen.getByText("At least 200 assets will be removed within minutes of saving.")).toBeTruthy();
    unmount();
    state.preview = { stale: 0, to_remove: 0, kept: {}, complete: true };
    state.save.mockImplementation((_body: unknown, options: { onSuccess: () => void }) => options.onSuccess());
    renderWithProviders(<AssetRetentionCard />);
    edit();
    type(/Removed after/, "120");
    expect(screen.getByText("No asset will be removed when you save.")).toBeTruthy();
    fireEvent.click(saveButton());
    expect(screen.getByText("Stale and removed assets saved. The check starts within minutes.")).toBeTruthy();
  });

  it("draws large counts compact, the exact sentence on focus", async () => {
    state.preview = { stale: 12345, to_remove: 4321, kept: { typed: 1234 }, complete: true };
    renderWithProviders(<AssetRetentionCard />);
    const line = screen.getByText("12.3K assets are stale today.");
    expect(screen.getByText("4.3K assets would be removed at the next daily check.")).toBeTruthy();
    expect(screen.getByText(/^1\.2K assets unseen for as long stay/)).toBeTruthy();
    fireEvent.focus(line);
    expect((await screen.findByRole("tooltip")).textContent).toContain("12,345 assets are stale today.");
  });

  it("saves with removal off whatever was left in the hidden age", () => {
    renderWithProviders(<AssetRetentionCard />);
    edit();
    type(/Removed after/, "abc");
    expect(saveButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole("switch"));
    fireEvent.click(saveButton());
    expect(state.save.mock.calls[0][0].fields.asset_retention).toEqual({ enabled: false, remove_after_days: 90 });
  });

  it("refuses to remove an asset before it is stale, unless removal is off", () => {
    renderWithProviders(<AssetRetentionCard />);
    edit();
    type(/Removed after/, "30");
    expect(screen.getByText("An asset is removed after it is stale: enter more than 30 days.")).toBeTruthy();
    expect(screen.queryByTestId("ctem-inventory.retention.preview")).toBeNull();
    expect(saveButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole("switch"));
    expect(saveButton().disabled).toBe(false);
  });
});
