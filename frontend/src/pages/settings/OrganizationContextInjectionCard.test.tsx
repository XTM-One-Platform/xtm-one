// Settings > Organization: "Use organization context in every agent" (#11533), read view at rest, the switch on Edit.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { OrganizationContextInjectionCard } from "./OrganizationContextInjectionCard";
import cardSource from "./OrganizationContextInjectionCard.tsx?raw";
import modeSelectSource from "@/components/organization-context-mode-select.tsx?raw";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

const get = vi.mocked(api.get);
const put = vi.mocked(api.put);

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/organization/injection") return { enabled: true };
    throw new Error(`unexpected GET ${path}`);
  });
  put.mockImplementation(async (_path: string, body: unknown) => body);
});

describe("OrganizationContextInjectionCard", () => {
  it("reads On at rest, never a disabled switch", async () => {
    renderWithProviders(<OrganizationContextInjectionCard />);
    const card = await screen.findByTestId("settings.organization.injection");
    await waitFor(() => expect(card.textContent).toContain("On"));
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("offers no category selection, at rest or on Edit (#5929)", async () => {
    renderWithProviders(<OrganizationContextInjectionCard />);
    const card = await screen.findByTestId("settings.organization.injection");
    await waitFor(() => expect(card.textContent).toContain("On"));
    expect(card.textContent).not.toContain("Preloaded organization categories");
    fireEvent.click(screen.getByRole("button", { name: "Edit organization context in agents" }));
    await screen.findByRole("switch", { name: /Use organization context in every agent/ });
    expect(card.textContent).not.toContain("Preloaded organization categories");
  });

  it("explains the switch as the identity block and get_organization, never inventory tools (#5929)", () => {
    expect(cardSource).toContain(
      "On: every agent set to Inherit starts each chat and run with the organization's identity (name, sector, regions, size, risk appetite) and can read the rest of the profile with get_organization.",
    );
    for (const source of [cardSource, modeSelectSource]) {
      expect(source).toContain("Off removes the block and get_organization.");
      expect(source).not.toMatch(/inventory size|the functions that query it|organization tools/);
    }
  });

  it("turns it off for every agent that inherits on Save", async () => {
    renderWithProviders(<OrganizationContextInjectionCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit organization context in agents" }));
    fireEvent.click(await screen.findByRole("switch", { name: /Use organization context in every agent/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/organization/injection", { enabled: false }),
    );
    await waitFor(() => expect(screen.queryByRole("switch")).toBeNull());
  });
});
