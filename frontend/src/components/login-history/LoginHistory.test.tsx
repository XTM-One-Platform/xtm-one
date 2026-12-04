// Login history: the profile card and the administrator's number
// (backend/app/api/v1/login_history.py).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock("@/lib/api", () => ({ api }));
const licence = vi.hoisted(() => ({ licensed: true }));
vi.mock("@/hooks/usePlatformConfig", async (original) => ({
  ...(await original<typeof import("@/hooks/usePlatformConfig")>()),
  useAgenticAIEnabled: () => licence.licensed,
  usePlatformConfig: () => ({ agentic_enabled: licence.licensed }),
  useIsXtmOne: () => true,
}));

import { LoginHistoryCard } from "./LoginHistoryCard";
import { LoginHistorySettingsCard } from "./LoginHistorySettingsCard";

describe("login history", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    licence.licensed = true;
    api.put.mockResolvedValue({ count: 10 });
  });

  it("lists the person's sign-ins with how they authenticated", async () => {
    api.get.mockResolvedValue({
      limit: 5,
      entries: [{ id: "1", signed_in_at: "2026-12-04T09:30:00Z", method: "saml" }],
    });
    renderWithProviders(<LoginHistoryCard />);
    expect(await screen.findByText("SSO (SAML)")).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith("/login-history");
  });

  it("shows nothing when the administrator shows none", async () => {
    api.get.mockResolvedValue({ limit: 0, entries: [] });
    renderWithProviders(<LoginHistoryCard />);
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByTestId("profile.login-history")).not.toBeInTheDocument());
  });

  it("asks for nothing without Enterprise Edition", () => {
    licence.licensed = false;
    renderWithProviders(<><LoginHistoryCard /><LoginHistorySettingsCard /></>);
    expect(screen.queryByTestId("profile.login-history")).not.toBeInTheDocument();
    expect(screen.getByText("Login history requires Enterprise Edition.")).toBeInTheDocument();
    expect(api.get).not.toHaveBeenCalled();
  });

  it("saves the number shown", async () => {
    api.get.mockResolvedValue({ count: 5 });
    renderWithProviders(<LoginHistorySettingsCard />);
    const input = await screen.findByRole("spinbutton", { name: "Sign-ins shown" });
    await waitFor(() => expect(input).toHaveValue(5));
    fireEvent.change(input, { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.put).toHaveBeenCalledWith("/login-history/settings", { count: 10 }));
  });
});
