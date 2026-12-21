// The sign-in that comes back to the XTM Hub's Connect link (#3605): opened with
// no session, /redirect/connect-xtm-hub keeps itself (query and hash) as the page
// the sign-in lands on again, and the real sign-in page, SSO callback included,
// lands there. No other page is kept, so a page opened with no session still
// signs in to the home page.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import { clearAllTokens, getToken } from "@/lib/api";
import { SESSION_RETURN_PATH_KEY } from "@/lib/session";

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useAuthConfig: () => ({ data: { min_password_length: 12, sso_providers: [] }, isError: false }),
  useLogin: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRegister: () => ({ mutate: vi.fn(), isPending: false, error: null }),
}));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  usePlatformName: (fallback: string) => fallback,
  usePlatformLogoUrl: () => "/logo.png",
  usePlatformLoginMessage: () => "",
}));
vi.mock("@/components/auth/SessionTimeoutWarning", () => ({ SessionTimeoutWarning: () => null }));
vi.mock("@/components/companion/AppLockGate", () => ({ AppLockGate: ({ children }: { children: React.ReactNode }) => <>{children}</> }));

import { ProtectedRoute } from "../App";
import Login from "./Login";

const LINK = "/redirect/connect-xtm-hub?from=https://example.org#top";

function Where() {
  const { pathname, search, hash } = useLocation();
  return <output data-testid="where">{`${pathname}${search}${hash}`}</output>;
}

/** The app's guard in front of stubs, with the real sign-in page: the browser's own URL is what the guard keeps. */
function draw(url: string) {
  window.history.replaceState({}, "", url);
  return renderWithProviders(
    <MemoryRouter initialEntries={[url]}>
      <Where />
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="/" element={<ProtectedRoute><div>home page</div></ProtectedRoute>} />
        <Route path="/agents" element={<ProtectedRoute><div>agents page</div></ProtectedRoute>} />
        <Route path="/redirect/connect-xtm-hub" element={<ProtectedRoute><div>connect link page</div></ProtectedRoute>} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  clearAllTokens();
  sessionStorage.clear();
});
afterEach(() => {
  clearAllTokens();
  sessionStorage.clear();
  window.history.replaceState({}, "", "/");
});

describe("ProtectedRoute with no session", () => {
  it("keeps the Connect link whole as the page to come back to, and goes to the sign-in page", () => {
    draw(LINK);
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBe(LINK);
    expect(screen.getByTestId("where").textContent).toBe("/login");
  });

  it("keeps no other page: they sign in to the home page, as before", () => {
    draw("/agents?tab=x");
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBeNull();
    expect(screen.getByTestId("where").textContent).toBe("/login");
  });
});

describe("the sign-in page, back to the Connect link", () => {
  it("an SSO sign-in lands on the Connect link, with its query and hash, and the page draws", async () => {
    draw(LINK);
    expect(screen.getByTestId("where").textContent).toBe("/login");

    // The identity provider's callback: the session token in the fragment, read on the hash change.
    window.history.replaceState({}, "", "/login#token=a-session-token");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });

    await waitFor(() => expect(screen.getByText("connect link page")).toBeInTheDocument());
    expect(getToken()).toBe("a-session-token");
    expect(screen.getByTestId("where").textContent).toBe(LINK);
    // Used once: the next sign-in goes home.
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBeNull();
  });

  it("an SSO sign-in after any other page lands on the home page", async () => {
    draw("/agents");
    window.history.replaceState({}, "", "/login#token=a-session-token");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });

    await waitFor(() => expect(screen.getByText("home page")).toBeInTheDocument());
    expect(screen.getByTestId("where").textContent).toBe("/");
  });
});
