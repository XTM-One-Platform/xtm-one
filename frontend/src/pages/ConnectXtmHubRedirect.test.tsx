// The XTM Hub's Connect link (#3605): /redirect/connect-xtm-hub sends an
// administrator to the Authorize dialog of the Filigran Experience page, tells
// a non-administrator to contact an administrator on a page they can reach,
// offers nothing on a trial platform, and does not exist in Copilot mode or with
// the flag off. The route is read from App.tsx, so the test breaks if it loses
// its guards or is made a prefix; the sign-in that comes back to it is covered
// by ConnectXtmHubRedirect.return-path.test.tsx.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { renderWithProviders } from "@/testing/providers";
import { XTM_HUB_CONNECT_PATH } from "@/lib/xtm-hub";

const flag = vi.hoisted(() => ({ on: true }));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: (name: string) => name === "FILIGRAN_EXPERIENCE" && flag.on,
  useFeatureFlagResolved: (name: string) => ({ enabled: name === "FILIGRAN_EXPERIENCE" && flag.on, isResolved: true, isError: false }),
}));

const who = vi.hoisted(() => ({ isAdmin: true, isLoading: false, hasUser: true }));
vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ user: who.hasUser ? { id: "u1" } : undefined, isAdmin: who.isAdmin, isLoading: who.isLoading }),
}));

const platform = vi.hoisted(() => ({
  mode: "xtm_one",
  license: null as { valid: boolean; license_type: string | null } | null,
}));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  usePlatformConfig: () => ({ platform_mode: platform.mode }),
  useXTMLicense: () => platform.license,
}));

import { FeatureFlagGate, XtmOneRoute } from "../App";
import ConnectXtmHubRedirect from "./ConnectXtmHubRedirect";

function Where() {
  const { pathname, search, hash } = useLocation();
  return <output data-testid="where">{`${pathname}${search}${hash}`}</output>;
}

/** The route as App.tsx declares it (its guards), around stubs of the pages it leads to. */
function draw(url: string) {
  return renderWithProviders(
    <MemoryRouter initialEntries={[url]}>
      <Where />
      <Routes>
        <Route path="/" element={<div>home page</div>} />
        <Route path="/filigran-experience" element={<div>filigran experience page</div>} />
        <Route
          path="/redirect/connect-xtm-hub"
          element={
            <FeatureFlagGate flag="FILIGRAN_EXPERIENCE">
              <XtmOneRoute>
                <ConnectXtmHubRedirect>
                  <div>home page</div>
                </ConnectXtmHubRedirect>
              </XtmOneRoute>
            </FeatureFlagGate>
          }
        />
        <Route path="*" element={<div>not found</div>} />
      </Routes>
    </MemoryRouter>,
  );
}
const where = () => screen.getByTestId("where").textContent;
const DEEP_LINK = XTM_HUB_CONNECT_PATH;

beforeEach(() => {
  flag.on = true;
  who.isAdmin = true;
  who.isLoading = false;
  who.hasUser = true;
  platform.mode = "xtm_one";
  platform.license = null;
});

describe("the /redirect/connect-xtm-hub route in App.tsx", () => {
  const routeLine = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf8")
    .split("\n")
    .find((line) => line.includes('<Route path="/redirect/connect-xtm-hub"'));

  it("is the exact path the Hub opens, behind the flag gate and the XTM One mode guard, and NOT behind the admin guard", () => {
    expect(DEEP_LINK).toBe("/redirect/connect-xtm-hub");
    expect(routeLine).toBeDefined();
    expect(routeLine).toContain('<FeatureFlagGate flag="FILIGRAN_EXPERIENCE">');
    expect(routeLine).toContain("<XtmOneRoute>");
    expect(routeLine).toContain("<ConnectXtmHubRedirect>");
    expect(routeLine).not.toContain("AdminRoute");
  });

  it("is not a prefix: no other /redirect/ route is declared or matched by it", () => {
    expect(routeLine).not.toMatch(/path="\/redirect[^"]*[/*:]"/);
    expect(routeLine).not.toMatch(/path="\/redirect\/connect-xtm-hub[/*:]/);
    const source = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf8");
    expect(source.match(/path="\/redirect\//g)).toHaveLength(1);
  });
});

describe("an administrator", () => {
  it("lands on the XTM Hub section of the Filigran Experience page, with the Authorize dialog requested", () => {
    draw(DEEP_LINK);
    expect(screen.getByText("filigran experience page")).toBeInTheDocument();
    expect(where()).toBe("/filigran-experience?connect=xtm-hub#xtm-hub");
  });

  it("is sent to the configured Hub, never to the Hub's `from`: the parameter is dropped", () => {
    draw(`${DEEP_LINK}?from=https://example.org&connect=other#top`);
    expect(where()).toBe("/filigran-experience?connect=xtm-hub#xtm-hub");
    expect(where()).not.toContain("example.org");
  });

  it("on a trial platform lands on the same page with no request: no Connect is offered", () => {
    platform.license = { valid: true, license_type: "trial" };
    draw(`${DEEP_LINK}?from=https://example.org`);
    expect(screen.getByText("filigran experience page")).toBeInTheDocument();
    expect(where()).toBe("/filigran-experience#xtm-hub");
  });

  it("waits for the profile before deciding: nothing is drawn, no redirect", () => {
    who.isLoading = true;
    who.isAdmin = false;
    draw(DEEP_LINK);
    expect(where()).toBe(DEEP_LINK);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("filigran experience page")).toBeNull();
  });
});

describe("a visitor whose profile failed to load", () => {
  it("is not told to contact an administrator (the role is unknown, isAdmin reads false): home, no dialog", () => {
    who.isAdmin = false;
    who.hasUser = false;
    draw(DEEP_LINK);
    expect(where()).toBe("/");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("a non-administrator", () => {
  beforeEach(() => {
    who.isAdmin = false;
  });

  it("sees a Contact your administrator dialog over the home page, with nothing to connect", () => {
    draw(`${DEEP_LINK}?from=https://example.org`);
    expect(screen.getByText("home page")).toBeInTheDocument();
    const dialog = screen.getByRole("dialog", { name: "Contact your administrator" });
    expect(
      within(dialog).getByText(
        "Only an administrator can connect XTM One to the XTM Hub. Ask your administrator to connect this platform from Administration > Filigran Experience.",
      ),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: /connect/i })).toBeNull();
    expect(screen.queryByText("filigran experience page")).toBeNull();
    // The Hub's `from` is read nowhere.
    expect(dialog).not.toHaveTextContent("example.org");
  });

  it("Close goes to the plain home page, which the dialog leaves", () => {
    draw(DEEP_LINK);
    const dialog = screen.getByRole("dialog", { name: "Contact your administrator" });
    fireEvent.click(within(dialog).getByText("Close"));
    expect(where()).toBe("/");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("home page")).toBeInTheDocument();
  });

  it("Escape leaves it the same way", () => {
    draw(DEEP_LINK);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(where()).toBe("/");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("goes home with no dialog on a trial platform, where nobody can connect", () => {
    platform.license = { valid: true, license_type: "trial" };
    draw(DEEP_LINK);
    expect(where()).toBe("/");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("home page")).toBeInTheDocument();
  });

  it("is translated in every catalog", () => {
    for (const [locale, title] of [
      ["fr", "Contactez votre administrateur"],
      ["es", "Contacte con su administrador"],
      ["ja", "管理者に連絡してください"],
    ]) {
      const { unmount } = renderWithProviders(
        <MemoryRouter initialEntries={[DEEP_LINK]}>
          <Routes>
            <Route path={DEEP_LINK} element={<ConnectXtmHubRedirect><div>home page</div></ConnectXtmHubRedirect>} />
          </Routes>
        </MemoryRouter>,
        { locale },
      );
      expect(screen.getByRole("dialog", { name: title })).toBeInTheDocument();
      unmount();
    }
  });
});

describe("where the link does not exist", () => {
  it.each([
    ["an administrator", true],
    ["a non-administrator", false],
  ])("Copilot mode sends %s home and shows no dialog", (_who, isAdmin) => {
    who.isAdmin = isAdmin;
    platform.mode = "copilot";
    draw(`${DEEP_LINK}?from=https://example.org`);
    expect(where()).toBe("/");
    expect(screen.getByText("home page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["an administrator", true],
    ["a non-administrator", false],
  ])("the flag off sends %s home and shows no dialog", (_who, isAdmin) => {
    who.isAdmin = isAdmin;
    flag.on = false;
    draw(DEEP_LINK);
    expect(where()).toBe("/");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a deeper path is not found, never the link", () => {
    draw(`${DEEP_LINK}/a`);
    expect(screen.getByText("not found")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
