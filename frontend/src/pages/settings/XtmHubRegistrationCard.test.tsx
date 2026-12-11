// The XTM Hub registration card: one listener for the popup's answer, kept
// across renders while the Hub window is open.

import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { IntlProvider } from "react-intl";
import { act, fireEvent, render, screen } from "@testing-library/react";

import { ToastProvider } from "@/components/ui/toast";
import { testQueryClient } from "@/testing/providers";
import { HOSTILE_URLS } from "@/testing/hostile-urls";
import type { XtmHubRegistration } from "@/types";
import { XtmHubRegistrationCard } from "./XtmHubRegistrationCard";

const unregistered: XtmHubRegistration = {
  status: "unregistered",
  hub_url: null,
  default_hub_url: "https://hub.example.com",
  registered_at: null,
  last_check_at: null,
  last_check_result: null,
  register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
};
let registration: XtmHubRegistration = unregistered;

const registerMutate = vi.fn();
const forgetMutate = vi.fn();
const checkMutate = vi.fn();

// Like TanStack Query v5: a new result object on every render, the same mutate.
vi.mock("@/hooks/api/useXtmHubApi", () => ({
  useXtmHubRegistration: () => ({ data: registration }),
  useRegisterXtmHub: () => ({ mutate: registerMutate, isPending: false }),
  useForgetXtmHubRegistration: () => ({ mutate: forgetMutate, isPending: false }),
  useCheckXtmHubRegistration: () => ({ mutate: checkMutate, isPending: false }),
}));

let xtmLicense: { valid: boolean; license_type: string | null } | null = null;

vi.mock("@/hooks/usePlatformConfig", () => ({
  useEdition: () => "community",
  usePlatformName: (fallback: string) => fallback,
  useXTMLicense: () => xtmLicense,
}));

// The providers with props that keep their identity across renders, so only
// the card's own dependencies can change between them.
const client = testQueryClient();
const messages = {};
const ignore = () => {};
function Providers({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <IntlProvider locale="en" messages={messages} onError={ignore}>
        <ToastProvider>{children}</ToastProvider>
      </IntlProvider>
    </QueryClientProvider>
  );
}

afterEach(() => {
  registration = unregistered;
  xtmLicense = null;
});

describe("XtmHubRegistrationCard", () => {
  it("listens once for the Hub window's answer, however often the card renders meanwhile", () => {
    const popup = { closed: false, close: vi.fn() } as unknown as Window;
    vi.spyOn(window, "open").mockReturnValue(popup);
    const listen = vi.spyOn(window, "addEventListener");
    const { rerender } = render(<XtmHubRegistrationCard />, { wrapper: Providers });

    fireEvent.click(screen.getByText("Register on the XTM Hub"));
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeTruthy();
    for (let i = 0; i < 3; i += 1) rerender(<XtmHubRegistrationCard />);

    expect(listen.mock.calls.filter(([type]) => type === "message")).toHaveLength(1);
    expect(window.open).toHaveBeenCalledTimes(1);
  });

  const registered = { ...registration, status: "registered" as const, hub_url: "https://hub.example.com" };

  it("offers to disconnect a registered platform without a trial licence", () => {
    registration = registered;
    xtmLicense = { valid: true, license_type: "standard" };
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    expect(screen.getByText("Unregister")).toBeTruthy();
    expect(screen.getByText("Forget locally")).toBeTruthy();
  });

  it("never offers to disconnect a trial's registration", () => {
    registration = registered;
    xtmLicense = { valid: true, license_type: "trial" };
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    expect(screen.getByText("Check now")).toBeTruthy();
    expect(screen.queryByText("Unregister")).toBeNull();
    expect(screen.queryByText("Forget locally")).toBeNull();
  });

  it("registers a trial only with the default XTM Hub, shown read-only", () => {
    registration = { ...registered, status: "unregistered", hub_url: null };
    xtmLicense = { valid: true, license_type: "trial" };
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    const field = screen.getByLabelText("XTM Hub URL") as HTMLInputElement;
    expect(field.value).toBe("https://hub.example.com");
    expect(field.readOnly).toBe(true);
  });
});

// The stored Hub address, once registered: a link only when it is a web
// address (`safeExternalUrl`, i.e. `lib/safe-url.ts`), else the text.
describe("XtmHubRegistrationCard Hub link", () => {
  const renderRegistered = (hubUrl: string) => {
    registration = { ...unregistered, status: "registered", hub_url: hubUrl, registered_at: "2026-10-01T00:00:00Z" };
    return render(<XtmHubRegistrationCard />, { wrapper: Providers });
  };
  const hrefs = (root: HTMLElement) => [...root.querySelectorAll("a")].map((a) => a.getAttribute("href"));

  it("links a web address", () => {
    const { container } = renderRegistered("https://hub.example.com");
    expect(hrefs(container)).toEqual(["https://hub.example.com/"]);
  });

  it.each(HOSTILE_URLS)("shows %s as text, never as a link", (_label, url) => {
    const { container } = renderRegistered(url);
    expect(hrefs(container)).toEqual([]);
    expect(container.textContent).toContain(url);
  });
});

// The legacy flow, as the card runs it today: the Hub window opened by
// Register / Unregister, its answer read from the one message that matches
// (source, origin, state), the token sent to the backend and the registration
// forgotten once the Hub says so. These pin the behaviour that is shared with
// `useXtmHubLegacyFlow`, so a move of that logic cannot change it unseen.
describe("XtmHubRegistrationCard legacy Hub flow", () => {
  const HUB = "https://hub.example.com";
  const TOKEN = "0b8e3a52-1f4d-4c6a-9d7e-2a5b8c1d3e4f";
  const registeredHub: XtmHubRegistration = { ...unregistered, status: "registered", hub_url: HUB, registered_at: "2026-10-01T00:00:00Z" };

  function openPopup() {
    const popup = { closed: false, close: vi.fn() } as unknown as Window;
    const open = vi.spyOn(window, "open").mockReturnValue(popup);
    return { popup, open };
  }
  function stateOf(open: ReturnType<typeof openPopup>["open"]): string {
    return new URL(String(open.mock.calls[0][0])).searchParams.get("state") ?? "";
  }
  function answer(popup: Window, data: unknown, origin = HUB) {
    act(() => {
      window.dispatchEvent(new MessageEvent("message", { data, origin, source: popup as unknown as MessageEventSource }));
    });
  }

  afterEach(() => {
    vi.restoreAllMocks();
    registerMutate.mockReset();
    forgetMutate.mockReset();
    checkMutate.mockReset();
  });

  it("opens the Hub's register page for this platform and stores the token the popup posts back", () => {
    const { popup, open } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    fireEvent.click(screen.getByText("Register on the XTM Hub"));
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${HUB}/redirect/register-xtmone`);
    expect(url.searchParams.get("platform_id")).toBe("platform-1");
    expect(open.mock.calls[0][1]).toBe("xtm-hub-registration");

    answer(popup, { action: "register", token: TOKEN, state: stateOf(open) });
    expect(registerMutate).toHaveBeenCalledTimes(1);
    expect(registerMutate.mock.calls[0][0]).toEqual({ hub_url: HUB, token: TOKEN });
    expect((popup.close as ReturnType<typeof vi.fn>)).toHaveBeenCalled();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("confirms the registration once the backend accepted the token, and reports a refusal", () => {
    const { popup, open } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });
    fireEvent.click(screen.getByText("Register on the XTM Hub"));
    answer(popup, { action: "register", token: TOKEN, state: stateOf(open) });

    const handlers = registerMutate.mock.calls[0][1] as { onSuccess: () => void; onError: (error: Error) => void };
    act(() => handlers.onSuccess());
    expect(screen.getByText("This platform is registered with the XTM Hub")).toBeTruthy();
    act(() => handlers.onError(new Error("The Hub refused the token")));
    expect(screen.getByText("XTM Hub registration failed")).toBeTruthy();
    expect(screen.getByText("The Hub refused the token")).toBeTruthy();
  });

  it("clears a token typed beforehand once the Hub confirms the token its popup posted", () => {
    const { popup, open } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });
    const field = () => screen.getByLabelText("Platform token") as HTMLInputElement;
    fireEvent.change(field(), { target: { value: TOKEN } });
    expect(field().value).toBe(TOKEN);

    // The field is unmounted while the popup is open: the typed value lives in the card.
    fireEvent.click(screen.getByText("Register on the XTM Hub"));
    answer(popup, { action: "register", token: TOKEN, state: stateOf(open) });
    expect(field().value).toBe(TOKEN);

    const handlers = registerMutate.mock.calls[0][1] as { onSuccess: () => void };
    act(() => handlers.onSuccess());
    expect(field().value).toBe("");
  });

  it("forgets the registration when the unregister page of the Hub answers", () => {
    registration = registeredHub;
    const { popup, open } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    fireEvent.click(screen.getByText("Unregister"));
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${HUB}/redirect/unregister-xtmone`);

    answer(popup, { action: "unregister", state: stateOf(open) });
    expect(forgetMutate).toHaveBeenCalledTimes(1);
    expect(registerMutate).not.toHaveBeenCalled();
    const handlers = forgetMutate.mock.calls[0][1] as { onSuccess: () => void };
    act(() => handlers.onSuccess());
    expect(screen.getByText("This platform is no longer registered with the XTM Hub")).toBeTruthy();
  });

  it("ignores a register answer to an unregister request", () => {
    registration = registeredHub;
    const { popup, open } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });
    fireEvent.click(screen.getByText("Unregister"));

    answer(popup, { action: "register", token: TOKEN, state: stateOf(open) });
    expect(registerMutate).not.toHaveBeenCalled();
    expect(forgetMutate).not.toHaveBeenCalled();
  });

  it("ignores a message with another state, another origin or another source, and keeps waiting", () => {
    const { popup, open } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });
    fireEvent.click(screen.getByText("Register on the XTM Hub"));
    const state = stateOf(open);

    answer(popup, { action: "register", token: TOKEN, state: "another-state" });
    answer(popup, { action: "register", token: TOKEN, state }, "https://evil.example.com");
    answer({ closed: false, close: vi.fn() } as unknown as Window, { action: "register", token: TOKEN, state });
    answer(popup, { action: "register", token: "not-a-token", state });

    expect(registerMutate).not.toHaveBeenCalled();
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeTruthy();
  });

  it("tells the user when the browser blocked the Hub window, and stays ready to retry", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    fireEvent.click(screen.getByText("Register on the XTM Hub"));
    expect(screen.getByText("XTM Hub registration failed")).toBeTruthy();
    expect(screen.getByText("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again.")).toBeTruthy();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
    expect(screen.getByText("Register on the XTM Hub")).toBeTruthy();
  });

  it("stops waiting when the user cancels, closing the Hub window", () => {
    const { popup } = openPopup();
    render(<XtmHubRegistrationCard />, { wrapper: Providers });
    fireEvent.click(screen.getByText("Register on the XTM Hub"));

    fireEvent.click(screen.getByText("Cancel"));
    expect((popup.close as ReturnType<typeof vi.fn>)).toHaveBeenCalled();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("keeps Check now, Unregister and Forget locally on a registered platform, and checks on demand", () => {
    registration = registeredHub;
    render(<XtmHubRegistrationCard />, { wrapper: Providers });

    expect(screen.getByText("Unregister")).toBeTruthy();
    expect(screen.getByText("Forget locally")).toBeTruthy();
    fireEvent.click(screen.getByText("Check now"));
    expect(checkMutate).toHaveBeenCalledTimes(1);
  });
});
