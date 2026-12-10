// The credentials a provider that signs people in with a code lists (#4684,
// UX round 1 B1 on #4693): no client ID or secret, only the sign-in's token.

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { Integration, ProviderCatalogItem } from "@/types";
import { StatusCard } from "./StatusCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const integration = {
  id: "i-1",
  provider: "flow",
  auth_type: "oauth",
  name: "Filigran Flow",
  status: "configured",
  has_client_id: false,
  has_client_secret: false,
  has_access_token: false,
} as unknown as Integration;

describe("StatusCard", () => {
  it("lists only the sign-in's token for a provider that signs in with a code", () => {
    const catalogEntry = { provider: "flow", device_sign_in: true } as ProviderCatalogItem;
    renderWithProviders(<StatusCard integration={integration} catalogEntry={catalogEntry} />);

    expect(screen.getByText("Sign-in with a code")).toBeTruthy();
    expect(screen.getByText("Access token (via sign-in)")).toBeTruthy();
    expect(screen.queryByText("Client ID")).toBeNull();
    expect(screen.queryByText("Client Secret")).toBeNull();
  });

  it("still lists the OAuth client of any other OAuth provider", () => {
    const catalogEntry = { provider: "github" } as ProviderCatalogItem;
    renderWithProviders(<StatusCard integration={{ ...integration, provider: "github" }} catalogEntry={catalogEntry} />);

    expect(screen.getByText("OAuth 2.0")).toBeTruthy();
    expect(screen.getByText("Client ID")).toBeTruthy();
    expect(screen.getByText("Client Secret")).toBeTruthy();
  });
});
