import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { IntlProvider } from "react-intl";
import { MemoryRouter } from "react-router-dom";

/**
 * The banner an administrator sees while the license that keeps single sign-on
 * and SCIM on ends soon: it names what stops, and only an administrator asks.
 */

const state = {
  role: "admin" as string,
  notice: null as null | { ends_at: string; sso: boolean; scim: boolean },
  enabled: [] as boolean[],
  xtmOne: true,
};

vi.mock("@/hooks/api/useAuthApi", () => ({ useMe: () => ({ data: { role: state.role } }) }));
vi.mock("@/hooks/api/useSsoApi", () => ({
  useSsoLicenseNotice: (enabled: boolean) => {
    state.enabled.push(enabled);
    return { data: enabled ? state.notice : undefined };
  },
}));

vi.mock("@/hooks/usePlatformConfig", () => ({ useIsXtmOne: () => state.xtmOne }));

const { SsoLicenseBanner } = await import("./SsoLicenseBanner");

function renderBanner() {
  return render(
    <IntlProvider locale="en" messages={{}} onError={() => {}}>
      <MemoryRouter>
        <SsoLicenseBanner />
      </MemoryRouter>
    </IntlProvider>,
  );
}

beforeEach(() => {
  state.role = "admin";
  state.notice = null;
  state.enabled = [];
  state.xtmOne = true;
});

describe("SsoLicenseBanner", () => {
  it("renders nothing while the license is not ending", () => {
    const { container } = renderBanner();
    expect(container).toBeEmptyDOMElement();
  });

  it("is never asked for a user who is not an administrator", () => {
    state.role = "user";
    state.notice = { ends_at: "2027-01-01T00:00:00Z", sso: true, scim: true };
    const { container } = renderBanner();
    expect(container).toBeEmptyDOMElement();
    expect(state.enabled.every((e) => e === false)).toBe(true);
  });

  it("names what stops, and links to the license", () => {
    state.notice = { ends_at: "2027-01-01T00:00:00Z", sso: true, scim: true };
    renderBanner();
    const banner = screen.getByTestId("sso-license-banner");
    expect(banner).toHaveTextContent(/The license ends on/);
    expect(banner).toHaveTextContent("Single sign-on then stops: users sign in with a password.");
    expect(banner).toHaveTextContent("SCIM provisioning then only deactivates and deletes accounts.");
    expect(screen.getByRole("link", { name: "Renew the license" })).toHaveAttribute("href", "/filigran-experience");
  });

  it("links to Settings > Platform in Copilot mode, which holds the license card there", () => {
    state.xtmOne = false;
    state.notice = { ends_at: "2027-01-01T00:00:00Z", sso: true, scim: false };
    renderBanner();
    expect(screen.getByRole("link", { name: "Renew the license" })).toHaveAttribute("href", "/settings/platform");
  });

  it("leaves out what is not in use", () => {
    state.notice = { ends_at: "2027-01-01T00:00:00Z", sso: false, scim: true };
    renderBanner();
    expect(screen.getByTestId("sso-license-banner")).not.toHaveTextContent("Single sign-on");
  });
});
