// The sign-in handoff card (#6106): the owner's pending request, read from the
// integration row the page loads, and the person picked from the directory.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { Integration } from "@/types";
import { SignInHandoffCard } from "./SignInHandoffCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn().mockResolvedValue([]), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const integration = (overrides: Partial<Integration> = {}) =>
  ({
    id: "i-1",
    provider: "example",
    auth_type: "oauth",
    name: "Signature service",
    has_client_id: true,
    can_manage: true,
    sign_in_handoff: null,
    ...overrides,
  }) as Integration;

const pending = {
  signer_user_id: "u-2",
  signer_name: "Lab Peer",
  requested_by_user_id: "u-1",
  requested_by_name: "Lab Owner",
  message: null,
  created_at: "2026-12-17T10:00:00Z",
  expires_at: "2026-12-24T10:00:00Z",
  is_viewer_signer: false,
};

describe("SignInHandoffCard", () => {
  it("shows the owner the pending request carried by the row, with Ask again and Cancel", () => {
    renderWithProviders(<SignInHandoffCard integration={integration({ sign_in_handoff: pending })} canManage />);

    expect(screen.getByText("Pending sign-in by Lab Peer")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Ask them again/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Cancel request/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Ask to sign in/ })).toBeNull();
  });

  it("names a colleague when the signer's name is unknown", () => {
    renderWithProviders(
      <SignInHandoffCard integration={integration({ sign_in_handoff: { ...pending, signer_name: null } })} canManage />,
    );

    expect(screen.getByText("Pending sign-in by A colleague")).toBeTruthy();
  });

  it("asks for a person picked from the directory, never a typed email", () => {
    renderWithProviders(<SignInHandoffCard integration={integration()} canManage />);

    expect(screen.getByLabelText("Person")).toBeTruthy();
    expect(screen.queryByRole("textbox", { name: /email/i })).toBeNull();
    expect(screen.getByText("Shown to them in their notification.")).toBeTruthy();
    expect((screen.getByRole("button", { name: /Ask to sign in/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("gives the designated signer who already sees the row the request and Connect", () => {
    const onAuthorize = vi.fn();
    renderWithProviders(
      <SignInHandoffCard
        integration={integration({ can_manage: false, is_company_managed: true, sign_in_handoff: { ...pending, is_viewer_signer: true } })}
        canManage={false}
        onAuthorize={onAuthorize}
      />,
    );

    expect(screen.getByText("Sign-in requested")).toBeTruthy();
    // A reader keeps what they had: no sign-in-only access is promised to end.
    expect(screen.getByText(/The request ends once you are signed in/)).toBeTruthy();
    expect(screen.queryByText(/nothing else of the integration is shared/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Connect/ }));
    expect(onAuthorize).toHaveBeenCalledTimes(1);
  });

  it("tells a sign-in-only signer that nothing else is shared", () => {
    renderWithProviders(
      <SignInHandoffCard
        integration={integration({ can_manage: false, sign_in_only: true, sign_in_handoff: { ...pending, is_viewer_signer: true } })}
        canManage={false}
        onAuthorize={vi.fn()}
      />,
    );

    expect(screen.getByText(/nothing else of the integration is shared/)).toBeTruthy();
  });

  it("shows nothing to a reader who cannot manage the row", () => {
    const { container } = renderWithProviders(<SignInHandoffCard integration={integration()} canManage={false} />);

    expect(container.textContent).toBe("");
  });
});
