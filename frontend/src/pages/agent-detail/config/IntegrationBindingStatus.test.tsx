import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import type { Integration } from "@/types";
import { IntegrationBindingIssue, IntegrationBindingStatusIcon } from "./IntegrationBindingStatus";

let viewer = { id: "u-1", isAdmin: false };
vi.mock("@/hooks/useAuth", () => ({
  useAuth: () => ({ user: { id: viewer.id }, isAdmin: viewer.isAdmin }),
}));

const render = (ui: ReactElement) => renderWithProviders(<MemoryRouter>{ui}</MemoryRouter>);

const integration = (overrides: Partial<Integration> = {}): Integration => ({
  id: "i-1",
  user_id: "u-1",
  provider: "jira",
  auth_type: "oauth",
  status: "connected",
  name: "MyJira",
  is_company_managed: false,
  scopes: null,
  required_scopes: null,
  has_access_token: true,
  ...overrides,
}) as Integration;

describe("IntegrationBindingIssue", () => {
  it("says nothing about a healthy integration", () => {
    render(<IntegrationBindingIssue integration={integration()} onAuthorize={vi.fn()} />);
    expect(screen.queryByText(/authorize/i)).toBeNull();
  });

  it("explains an OAuth integration nobody authorized and starts the sign-in from the row", () => {
    const onAuthorize = vi.fn();
    render(<IntegrationBindingIssue integration={integration({ status: "configured", has_access_token: false })} onAuthorize={onAuthorize} />);
    expect(screen.getByText("The OAuth credentials are set but nobody has authorized the connection yet.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Authorize" }));
    expect(onAuthorize).toHaveBeenCalledWith("i-1");
  });

  it("offers Re-authorize when the stored token no longer works", () => {
    render(<IntegrationBindingIssue integration={integration({ connection_test_status: "error" })} onAuthorize={vi.fn()} />);
    expect(screen.getByText(/the access token may have expired/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Re-authorize" })).toBeTruthy();
  });

  it("reads the viewer's own account on an integration each person connects themselves", () => {
    const base = integration({ user_id: "u-2", credential_mode: "per_user", uses_own_credential: true, my_credential: null });
    const { unmount } = render(<IntegrationBindingIssue integration={base} onAuthorize={vi.fn()} />);
    expect(screen.getByText("You have not connected your own account on this integration yet.")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Connect your account with/ })).toBeTruthy();
    unmount();
    render(
      <IntegrationBindingIssue
        integration={{ ...base, my_credential: { status: "reauthorize", has_access_token: true, token_expires_at: null, connected_at: null, updated_at: null } }}
        onAuthorize={vi.fn()}
      />,
    );
    expect(screen.getByText("Your authorization expired or was revoked: connect your account again.")).toBeTruthy();
  });

  it("sends a viewer who may not authorize to the integration and says who can", () => {
    render(
      <IntegrationBindingIssue
        integration={integration({ user_id: "u-2", is_company_managed: true, status: "configured", has_access_token: false })}
        onAuthorize={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Authorize" })).toBeNull();
    expect(screen.getByText(/Ask an administrator to authorize it\./)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open the integration" }).getAttribute("href")).toBe("/integrations/i-1");
  });

  it("lets an administrator authorize a company-managed integration", () => {
    viewer = { id: "u-9", isAdmin: true };
    try {
      render(
        <IntegrationBindingIssue
          integration={integration({ user_id: null, is_company_managed: true, status: "configured", has_access_token: false })}
          onAuthorize={vi.fn()}
        />,
      );
      expect(screen.getByRole("button", { name: "Authorize" })).toBeTruthy();
    } finally {
      viewer = { id: "u-1", isAdmin: false };
    }
  });

  it("points a failed API-key integration at its page, with no sign-in to offer", () => {
    render(<IntegrationBindingIssue integration={integration({ auth_type: "api_key", connection_test_status: "error" })} onAuthorize={vi.fn()} />);
    expect(screen.getByText("The last connection test failed: check the integration's credentials.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /authorize/i })).toBeNull();
    expect(screen.getByRole("link", { name: "Open the integration" })).toBeTruthy();
  });
});

describe("IntegrationBindingStatusIcon", () => {
  it("carries the reason as its accessible name", () => {
    render(<IntegrationBindingStatusIcon integration={integration({ status: "configured", has_access_token: false })} />);
    expect(screen.getByRole("img", { name: /Pre-configured\. The OAuth credentials are set/ })).toBeTruthy();
  });

  it("names a healthy integration by its status alone", () => {
    render(<IntegrationBindingStatusIcon integration={integration()} />);
    expect(screen.getByRole("img", { name: "Connected" })).toBeTruthy();
  });
});
