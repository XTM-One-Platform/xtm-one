// The XTM Hub card of Filigran Experience (#3599): the three connection
// states and their rows, the actions each allows, the trial lock, the
// reachability lock (backend and browser), the check made once per visit, the
// Hub tab handshake Connect runs (#3601) and Disconnect runs behind a
// confirmation (#3602).

import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { IntlProvider } from "react-intl";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";

import { ToastProvider } from "@/components/ui/toast";
import { testQueryClient } from "@/testing/providers";
import type { XtmHubRegistration } from "@/types";
import { XtmHubExperienceCard } from "./XtmHubExperienceCard";

const HUB = "https://hub.example.com";
const base: XtmHubRegistration = {
  status: "unregistered",
  hub_url: null,
  default_hub_url: HUB,
  registered_at: null,
  last_check_at: null,
  last_check_result: null,
  connected: false,
  not_connected_reason: null,
  connected_by_name: null,
  hub_organization_name: null,
  register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
};
const connected: XtmHubRegistration = {
  ...base,
  status: "registered",
  hub_url: HUB,
  registered_at: "2026-10-01T09:30:00Z",
  last_check_at: "2026-11-02T14:05:00Z",
  last_check_result: "active",
  connected: true,
  connected_by_name: "Ada Lovelace",
  hub_organization_name: "Acme Security",
};
const lost: XtmHubRegistration = {
  ...connected,
  status: "lost_connectivity",
  last_check_result: "inactive",
  connected: false,
  not_connected_reason: "connectivity_lost",
};
const idChanged: XtmHubRegistration = {
  ...base,
  status: "needs_reregistration",
  hub_url: HUB,
  connected: false,
  not_connected_reason: "platform_id_changed",
  hub_organization_name: "Acme Security",
};

const hub = vi.hoisted(() => ({
  registration: undefined as XtmHubRegistration | undefined,
  hubReachable: true as boolean | null | undefined,
  statusFetching: false,
  statusError: false,
  check: { isPending: false, isFetching: false, error: null as Error | null },
  browser: "reachable" as "pending" | "reachable" | "unreachable" | "unknown",
  xtmLicense: null as { valid: boolean; license_type: string | null } | null,
  registerPending: false,
  forgetPending: false,
}));
const refetchStatus = vi.fn();
const registerMutate = vi.fn();
const forgetMutate = vi.fn();

// Like TanStack Query v5: a new result object on every render, the same mutate.
vi.mock("@/hooks/api/useXtmHubApi", () => ({
  useXtmHubRegistration: () => ({ data: hub.registration }),
  useXtmHubRegistrationStatus: () => ({
    data: hub.hubReachable === undefined ? undefined : { hub_reachable: hub.hubReachable },
    isFetching: hub.statusFetching,
    isError: hub.statusError,
    refetch: refetchStatus,
  }),
  useXtmHubCheckOnLoad: () => ({ ...hub.check }),
  useRegisterXtmHub: () => ({ mutate: registerMutate, isPending: hub.registerPending }),
  useForgetXtmHubRegistration: () => ({ mutate: forgetMutate, isPending: hub.forgetPending }),
}));
vi.mock("@/hooks/useXtmHubBrowserReachable", () => ({ useXtmHubBrowserReachable: () => hub.browser }));
vi.mock("@/hooks/usePlatformConfig", () => ({
  useEdition: () => "community",
  usePlatformName: (fallback: string) => fallback,
  useXTMLicense: () => hub.xtmLicense,
}));

// Providers with props that keep their identity across renders.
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

function renderCard(registration: XtmHubRegistration | undefined, landing?: { requested: boolean; consume: () => void }) {
  hub.registration = registration;
  return render(<XtmHubExperienceCard landing={landing} />, { wrapper: Providers });
}
const labels = () => screen.queryAllByRole("term").map((el) => el.textContent);
const valueOf = (label: string) => {
  const term = screen.getAllByRole("term").find((el) => el.textContent === label);
  if (!term) throw new Error(`No row labelled ${label}`);
  return term.nextElementSibling as HTMLElement;
};
const button = (name: string) => screen.queryByRole("button", { name });

beforeEach(() => {
  hub.registration = undefined;
  hub.hubReachable = true;
  hub.statusFetching = false;
  hub.statusError = false;
  hub.check = { isPending: false, isFetching: false, error: null };
  hub.browser = "reachable";
  hub.xtmLicense = null;
  hub.registerPending = false;
  hub.forgetPending = false;
});
afterEach(() => {
  vi.restoreAllMocks();
  refetchStatus.mockReset();
  registerMutate.mockReset();
  forgetMutate.mockReset();
});

describe("XtmHubExperienceCard states", () => {
  it("Connected: status, date, last successful check, who connected and the workspace, in that order, with Disconnect and the Hub link", () => {
    renderCard(connected);

    expect(labels()).toEqual(["Connection status", "Connection date", "Last successful check", "Connected by", "Workspace"]);
    expect(valueOf("Connection status")).toHaveTextContent("Connected");
    expect(valueOf("Connection status").querySelector("[data-tone]")).toHaveAttribute("data-tone", "green");
    expect(valueOf("Connection date")).toHaveTextContent("Oct 1, 2026");
    expect(valueOf("Last successful check")).toHaveTextContent("Nov 2, 2026");
    expect(valueOf("Connected by")).toHaveTextContent("Ada Lovelace");
    expect(valueOf("Workspace")).toHaveTextContent("Acme Security");
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
    expect(button("Connect to XTM Hub")).toBeNull();
    expect(screen.getByRole("link", { name: "Open XTM Hub" })).toHaveAttribute("href", `${HUB}/`);
    expect(screen.queryByText("Check now")).toBeNull();
    expect(screen.getByRole("heading", { level: 2, name: "XTM Hub" })).toBeInTheDocument();
  });

  it("Connected by a deployer's automatic registration reads Not applicable", () => {
    renderCard({ ...connected, connected_by_name: null });
    expect(valueOf("Connected by")).toHaveTextContent("Not applicable");
  });

  it("Connectivity lost: a red status, the last successful check and the last known workspace, Connect and the Hub link, no Disconnect", () => {
    renderCard(lost);

    expect(labels()).toEqual(["Connection status", "Last successful check", "Workspace"]);
    expect(valueOf("Connection status")).toHaveTextContent("Connectivity lost");
    expect(valueOf("Connection status").querySelector("[data-tone]")).toHaveAttribute("data-tone", "red");
    expect(valueOf("Last successful check")).toHaveTextContent("Nov 2, 2026");
    expect(valueOf("Workspace")).toHaveTextContent("Acme Security");
    expect(button("Connect to XTM Hub")).toBeEnabled();
    expect(button("Disconnect from XTM Hub")).toBeNull();
    expect(screen.getByRole("link", { name: "Open XTM Hub" })).toBeInTheDocument();
  });

  it("Not connected: the pitch, a neutral status, no workspace row, the four tiles, the Hub link then Connect", () => {
    renderCard(base);

    expect(screen.getByText("Extend and scale your XTM One experience")).toBeInTheDocument();
    expect(labels()).toEqual(["Connection status"]);
    expect(valueOf("Connection status")).toHaveTextContent("Not connected");
    expect(valueOf("Connection status").querySelector("[data-tone]")).toHaveAttribute("data-tone", "neutral");
    expect(screen.queryByText("Workspace")).toBeNull();
    for (const tile of ["XTM Platform free trial", "Pre-built content", "XTM Platform Roadmap", "Academy"]) {
      expect(screen.getByText(tile)).toBeInTheDocument();
    }
    expect(button("Connect to XTM Hub")).toBeEnabled();
    expect(button("Disconnect from XTM Hub")).toBeNull();
    const footer = [...screen.getByRole("link", { name: "Open XTM Hub" }).parentElement!.children].map((el) => el.textContent?.trim());
    expect(footer).toEqual(["Open XTM Hub", "Connect to XTM Hub"]);
  });

  it("a platform id change is Not connected, explained, never showing the stale workspace", () => {
    renderCard(idChanged);

    expect(valueOf("Connection status")).toHaveTextContent("Not connected");
    expect(
      screen.getByText("This platform's identifier changed since it was registered. Register it again to keep it on the XTM Hub."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Workspace")).toBeNull();
    expect(screen.queryByText("Acme Security")).toBeNull();
    expect(button("Connect to XTM Hub")).toBeEnabled();
  });

  it("Connected before the Hub named its workspace: the row stays with an empty value, no placeholder", () => {
    renderCard({ ...connected, hub_organization_name: null });

    expect(labels()).toContain("Workspace");
    expect(valueOf("Workspace")).toBeEmptyDOMElement();
    expect(valueOf("Workspace").querySelector("[data-tone]")).toBeNull();
  });

  it("never offers the platform-token paste, in any state", () => {
    for (const registration of [connected, lost, base, idChanged]) {
      const { unmount } = renderCard(registration);
      expect(screen.queryByText("The XTM Hub showed a platform token instead")).toBeNull();
      expect(screen.queryByLabelText("Platform token")).toBeNull();
      expect(screen.queryByText("Forget locally")).toBeNull();
      unmount();
    }
  });

  it("keeps the anchor of the card", () => {
    const { container } = renderCard(connected);
    expect(container.querySelector("#xtm-hub")).not.toBeNull();
  });

  it("waits with a spinner while the first answer or the check is pending, never showing a state it does not know", () => {
    renderCard(undefined);
    expect(screen.getByText("Checking the XTM Hub connection...")).toBeInTheDocument();
    expect(screen.queryAllByRole("term")).toHaveLength(0);

    cleanup();
    hub.check = { isPending: true, isFetching: true, error: null };
    renderCard(connected);
    expect(screen.getByText("Checking the XTM Hub connection...")).toBeInTheDocument();
    expect(screen.queryByText("Ada Lovelace")).toBeNull();
    expect(button("Disconnect from XTM Hub")).toBeDisabled();
  });
});

describe("XtmHubExperienceCard trial licence", () => {
  beforeEach(() => {
    hub.xtmLicense = { valid: true, license_type: "trial" };
  });

  it.each([
    ["connected", connected],
    ["connectivity lost", lost],
    ["not connected", base],
    ["platform id changed", idChanged],
  ])("offers neither Connect nor Disconnect when %s, and keeps the link to the Hub", (_name, registration) => {
    renderCard(registration);
    expect(button("Connect to XTM Hub")).toBeNull();
    expect(button("Disconnect from XTM Hub")).toBeNull();
    expect(screen.getByRole("link", { name: "Open XTM Hub" })).toBeInTheDocument();
  });

  it("does not treat an expired or standard licence as a trial", () => {
    hub.xtmLicense = { valid: false, license_type: "trial" };
    renderCard(connected);
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
    cleanup();
    hub.xtmLicense = { valid: true, license_type: "standard" };
    renderCard(lost);
    expect(button("Connect to XTM Hub")).toBeEnabled();
  });
});

describe("XtmHubExperienceCard unreachable Hub", () => {
  const reachable = "Connect and Disconnect are unavailable until the XTM Hub can be reached.";

  it("locks Disconnect when the backend cannot reach the Hub, and says why", () => {
    hub.hubReachable = false;
    renderCard(connected);

    const disconnect = button("Disconnect from XTM Hub")!;
    expect(disconnect).toBeDisabled();
    expect(screen.getByText(reachable)).toBeInTheDocument();
    expect(screen.getByText("XTM One cannot reach the XTM Hub.")).toBeInTheDocument();
    expect(screen.queryByText("Your browser cannot reach the XTM Hub.")).toBeNull();
    const reason = document.getElementById(disconnect.getAttribute("aria-describedby")!);
    expect(reason).toHaveTextContent("XTM One cannot reach the XTM Hub.");
  });

  it("locks Connect when the browser cannot reach the Hub, and says why", () => {
    hub.browser = "unreachable";
    renderCard(base);

    const connect = button("Connect to XTM Hub")!;
    expect(connect).toBeDisabled();
    expect(screen.getByText("Your browser cannot reach the XTM Hub.")).toBeInTheDocument();
    expect(screen.queryByText("XTM One cannot reach the XTM Hub.")).toBeNull();
    expect(document.getElementById(connect.getAttribute("aria-describedby")!)).toHaveTextContent(reachable);
    // The link to the Hub is navigation: it stays usable.
    expect(screen.getByRole("link", { name: "Open XTM Hub" })).toBeInTheDocument();
  });

  it("names both sides when neither reaches the Hub, and does not click through", () => {
    hub.hubReachable = false;
    hub.browser = "unreachable";
    const open = vi.spyOn(window, "open");
    renderCard(lost);

    expect(screen.getByText("XTM One cannot reach the XTM Hub. Your browser cannot reach the XTM Hub.")).toBeInTheDocument();
    fireEvent.click(button("Connect to XTM Hub")!);
    expect(open).not.toHaveBeenCalled();
  });

  it("locks the actions without a reason while an answer is pending: no flash of an unreachable Hub", () => {
    hub.browser = "pending";
    renderCard(connected);
    expect(button("Disconnect from XTM Hub")).toBeDisabled();
    expect(screen.queryByText(reachable)).toBeNull();

    cleanup();
    hub.browser = "reachable";
    hub.statusFetching = true;
    renderCard(lost);
    expect(button("Connect to XTM Hub")).toBeDisabled();
    expect(screen.queryByText(reachable)).toBeNull();
  });

  it("does not lock on an answer that cannot tell: a browser probe the page policy blocked, or no backend answer", () => {
    hub.browser = "unknown";
    hub.hubReachable = null;
    renderCard(connected);
    expect(button("Disconnect from XTM Hub")).toBeEnabled();

    cleanup();
    hub.statusError = true;
    hub.hubReachable = undefined;
    renderCard(lost);
    expect(button("Connect to XTM Hub")).toBeEnabled();
  });
});

// The check itself, sent once per visit and surviving StrictMode, is pinned with the real
// query client in XtmHubExperienceCard.strict-mode.test.tsx.
describe("XtmHubExperienceCard check", () => {
  it("tells the user when the check failed and keeps the last known data, reading the reachability anew", () => {
    hub.check = { isPending: false, isFetching: false, error: new Error("The XTM Hub check failed") };
    renderCard(connected);

    expect(screen.getByText("XTM Hub registration failed")).toBeInTheDocument();
    expect(screen.getByText("The XTM Hub check failed")).toBeInTheDocument();
    expect(refetchStatus).toHaveBeenCalledTimes(1);
    expect(valueOf("Connected by")).toHaveTextContent("Ada Lovelace");
  });

  it("has no Check now button", () => {
    for (const registration of [connected, lost, base]) {
      const { unmount } = renderCard(registration);
      expect(screen.queryByText(/check now/i)).toBeNull();
      unmount();
    }
  });
});

describe("XtmHubExperienceCard Connect runs the Hub tab handshake", () => {
  const TOKEN = "11111111-1111-4111-8111-111111111111";
  function openTab() {
    const tab = { closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    return { tab, open };
  }
  const stateOf = (open: ReturnType<typeof openTab>["open"]) =>
    new URL(String(open.mock.calls[0][0])).searchParams.get("state") ?? "";
  const answer = (tab: unknown, data: unknown) =>
    act(() => {
      window.dispatchEvent(new MessageEvent("message", { data, origin: HUB, source: tab as MessageEventSource }));
    });

  it.each([
    ["Not connected", base],
    ["Connectivity lost", lost],
  ])("Connect (%s) opens the Hub's register page in the named tab and waits for its answer", (_name, registration) => {
    const { open } = openTab();
    renderCard(registration);

    fireEvent.click(button("Connect to XTM Hub")!);
    // A tab opened by name, with no popup features.
    expect(open).toHaveBeenCalledWith(expect.any(String), "xtm-hub-registration");
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${HUB}/redirect/register-xtmone`);
    expect(url.searchParams.get("platform_id")).toBe("platform-1");
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeInTheDocument();
    expect(button("Connect to XTM Hub")).toBeNull();
  });

  it("hands the token of the Hub's answer to the registration", async () => {
    const { tab, open } = openTab();
    renderCard(base);
    fireEvent.click(button("Connect to XTM Hub")!);

    answer(tab, { action: "register", token: TOKEN, state: stateOf(open) });
    await act(async () => {});
    expect(registerMutate).toHaveBeenCalledTimes(1);
    expect(registerMutate.mock.calls[0][0]).toEqual({ hub_url: HUB, token: TOKEN });
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("tells a blocked Hub tab and shows Connect again", async () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    renderCard(base);

    fireEvent.click(button("Connect to XTM Hub")!);
    await act(async () => {});
    expect(screen.getByText("XTM Hub registration failed")).toBeInTheDocument();
    expect(screen.getByText("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again.")).toBeInTheDocument();
    expect(button("Connect to XTM Hub")).toBeEnabled();
  });

  it("Connect targets the default Hub when no Hub is stored (after a registration the Hub did not know)", () => {
    const { open } = openTab();
    renderCard({ ...base, default_hub_url: "https://default-hub.example.com" });

    fireEvent.click(button("Connect to XTM Hub")!);
    expect(String(open.mock.calls[0][0])).toMatch(/^https:\/\/default-hub\.example\.com\/redirect\/register-xtmone\?/);
  });

  it("can stop waiting for the Hub tab, which closes it", async () => {
    const { tab } = openTab();
    renderCard(base);
    fireEvent.click(button("Connect to XTM Hub")!);

    fireEvent.click(within(screen.getByTestId("experience-xtm-hub-card")).getByText("Cancel"));
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
    expect(button("Connect to XTM Hub")).toBeEnabled();
    await act(async () => {});
    expect(screen.queryByText("XTM Hub registration failed")).toBeNull();
    expect(tab.close).toHaveBeenCalledTimes(1);
  });

  it("locks Connect while the token is being registered", () => {
    hub.registerPending = true;
    renderCard(base);
    expect(button("Connect to XTM Hub")).toBeDisabled();
  });

  it("locks Disconnect while the token is being registered", () => {
    hub.registerPending = true;
    renderCard(connected);
    expect(button("Disconnect from XTM Hub")).toBeDisabled();
  });

  it("renders, with its actions held back and no hint, when the stored Hub address is not a web address", () => {
    const open = vi.spyOn(window, "open");
    renderCard({ ...base, hub_url: "not a url" });

    expect(screen.getByTestId("experience-xtm-hub-card")).toBeInTheDocument();
    expect(button("Connect to XTM Hub")).toBeDisabled();
    fireEvent.click(button("Connect to XTM Hub")!);
    expect(open).not.toHaveBeenCalled();
    cleanup();

    renderCard({ ...connected, hub_url: "not a url" });
    expect(button("Disconnect from XTM Hub")).toBeDisabled();
  });

  it("holds Connect and Disconnect back for a stored address the registration rule refuses (http beyond this machine)", () => {
    const open = vi.spyOn(window, "open");
    renderCard({ ...base, hub_url: "http://hub.example.com" });

    expect(button("Connect to XTM Hub")).toBeDisabled();
    fireEvent.click(button("Connect to XTM Hub")!);
    expect(open).not.toHaveBeenCalled();
    cleanup();

    renderCard({ ...connected, hub_url: "http://hub.example.com" });
    expect(button("Disconnect from XTM Hub")).toBeDisabled();
  });

  it("never blames the browser when the stored Hub address is not a web address, whatever the probe read", () => {
    hub.browser = "unreachable";
    renderCard({ ...connected, hub_url: "not a url" });

    expect(button("Disconnect from XTM Hub")).toBeDisabled();
    expect(screen.queryByText("Your browser cannot reach the XTM Hub.")).toBeNull();
  });
});

describe("XtmHubExperienceCard Disconnect runs the Hub tab handshake behind a confirmation", () => {
  function openTab() {
    const tab = { closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    return { tab, open };
  }
  const stateOf = (open: ReturnType<typeof openTab>["open"], call = 0) =>
    new URL(String(open.mock.calls[call][0])).searchParams.get("state") ?? "";
  const answer = (tab: unknown, data: unknown) =>
    act(() => {
      window.dispatchEvent(new MessageEvent("message", { data, origin: HUB, source: tab as MessageEventSource }));
    });
  const dialog = () => screen.getByRole("dialog");
  const card = () => within(screen.getByTestId("experience-xtm-hub-card"));
  /** Click Disconnect, then confirm it in the dialog. */
  const disconnect = () => {
    fireEvent.click(button("Disconnect from XTM Hub")!);
    fireEvent.click(within(dialog()).getByRole("button", { name: "Disconnect" }));
  };

  it("asks for a confirmation first, and opens no tab and sends nothing", () => {
    const { open } = openTab();
    renderCard(connected);

    fireEvent.click(button("Disconnect from XTM Hub")!);
    expect(within(dialog()).getByText("Disconnect from the XTM Hub?")).toBeInTheDocument();
    expect(
      within(dialog()).getByText(
        "XTM One opens the XTM Hub in a new tab to remove this platform there. Once the XTM Hub confirms, XTM One forgets the connection: the stored token, who connected it and the workspace. Nothing changes if you cancel or close the tab.",
      ),
    ).toBeInTheDocument();
    expect(open).not.toHaveBeenCalled();
    expect(forgetMutate).not.toHaveBeenCalled();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("Cancel in the confirmation changes nothing: no tab, no request, Disconnect still there", () => {
    const { open } = openTab();
    renderCard(connected);

    fireEvent.click(button("Disconnect from XTM Hub")!);
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(open).not.toHaveBeenCalled();
    expect(forgetMutate).not.toHaveBeenCalled();
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("confirming opens the Hub's unregister page in the named tab from that very click, and waits for its answer", () => {
    const { open } = openTab();
    renderCard(connected);
    fireEvent.click(button("Disconnect from XTM Hub")!);
    expect(open).not.toHaveBeenCalled();

    fireEvent.click(within(dialog()).getByRole("button", { name: "Disconnect" }));
    // Checked with nothing awaited since the click: the tab opened inside the click, so the browser lets it.
    expect(open).toHaveBeenCalledTimes(1);
    // A tab opened by name, with no popup features.
    expect(open).toHaveBeenCalledWith(expect.any(String), "xtm-hub-registration");
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${HUB}/redirect/unregister-xtmone`);
    expect(url.searchParams.get("platform_id")).toBe("platform-1");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeInTheDocument();
    expect(button("Disconnect from XTM Hub")).toBeNull();
    expect(forgetMutate).not.toHaveBeenCalled();
  });

  it("moves the focus to the Cancel of the waiting notice, the button the click came from being gone", () => {
    openTab();
    renderCard(connected);

    disconnect();
    expect(card().getByRole("button", { name: "Cancel" })).toHaveFocus();
  });

  it("forgets the registration only on the Hub's unregister answer", async () => {
    const { tab, open } = openTab();
    renderCard(connected);
    disconnect();

    answer(tab, { action: "unregister", state: "another-state" });
    await act(async () => {});
    expect(forgetMutate).not.toHaveBeenCalled();
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeInTheDocument();

    answer(tab, { action: "unregister", state: stateOf(open) });
    await act(async () => {});
    expect(forgetMutate).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("then shows Not connected, and Connect registers again through the Hub tab", async () => {
    const { tab, open } = openTab();
    const { rerender } = renderCard(connected);
    disconnect();
    answer(tab, { action: "unregister", state: stateOf(open) });
    await act(async () => {});

    // What the forget mutation's cache update gives the card.
    hub.registration = base;
    rerender(<XtmHubExperienceCard />);
    expect(valueOf("Connection status")).toHaveTextContent("Not connected");
    expect(button("Disconnect from XTM Hub")).toBeNull();
    expect(button("Connect to XTM Hub")).toBeEnabled();

    fireEvent.click(button("Connect to XTM Hub")!);
    expect(open).toHaveBeenCalledTimes(2);
    expect(String(open.mock.calls[1][0])).toContain("/redirect/register-xtmone?");
    answer(tab, { action: "register", token: "11111111-1111-4111-8111-111111111111", state: stateOf(open, 1) });
    await act(async () => {});
    expect(registerMutate).toHaveBeenCalledTimes(1);
  });

  it("can stop waiting for the Hub tab: silent, nothing forgotten, Disconnect clickable again", async () => {
    const { tab } = openTab();
    renderCard(connected);
    disconnect();

    fireEvent.click(card().getByText("Cancel"));
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
    await act(async () => {});
    expect(screen.queryByText("XTM Hub disconnection failed")).toBeNull();
    expect(screen.queryByText("XTM Hub disconnection cancelled. This platform is still connected.")).toBeNull();
    expect(forgetMutate).not.toHaveBeenCalled();
    expect(tab.close).toHaveBeenCalledTimes(1);
  });

  it("a cancel on the Hub tells it is still connected, forgets nothing and leaves Disconnect to retry", async () => {
    const { tab, open } = openTab();
    renderCard(connected);
    disconnect();

    answer(tab, { action: "cancel", state: stateOf(open) });
    await act(async () => {});
    expect(screen.getByText("XTM Hub disconnection cancelled. This platform is still connected.")).toBeInTheDocument();
    expect(forgetMutate).not.toHaveBeenCalled();
    expect(valueOf("Connection status")).toHaveTextContent("Connected");
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
  });

  it("a blocked Hub tab is told, forgets nothing and leaves Disconnect to retry", async () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    renderCard(connected);

    disconnect();
    await act(async () => {});
    expect(screen.getByText("XTM Hub disconnection failed")).toBeInTheDocument();
    expect(screen.getByText("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again.")).toBeInTheDocument();
    expect(forgetMutate).not.toHaveBeenCalled();
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
  });

  it("locks Disconnect while the local registration is being forgotten, with no waiting notice left", () => {
    hub.forgetPending = true;
    renderCard(connected);

    expect(button("Disconnect from XTM Hub")).toBeDisabled();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
  });

  it("opens no tab, even confirmed, when the Hub cannot be reached", () => {
    hub.hubReachable = false;
    const open = openTab().open;
    renderCard(connected);

    expect(button("Disconnect from XTM Hub")).toBeDisabled();
    fireEvent.click(button("Disconnect from XTM Hub")!);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(open).not.toHaveBeenCalled();
  });

  it("offers no popup and no local-only way out on the card", () => {
    const open = openTab().open;
    renderCard(connected);

    disconnect();
    expect(open.mock.calls[0]).toHaveLength(2);
    expect(screen.queryByText("Forget locally")).toBeNull();
    expect(forgetMutate).not.toHaveBeenCalled();
  });
});

describe("XtmHubExperienceCard Authorize dialog, landing from the Hub's Connect link (#3605)", () => {
  const STORED = "https://hub.stored.example.com";
  const dialog = () => screen.getByRole("dialog", { name: "Authorize connection" });
  const landing = () => ({ requested: true, consume: vi.fn() });
  function openTab() {
    const tab = { closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    return { tab, open };
  }

  it.each([
    ["Not connected", base],
    ["Connectivity lost", lost],
  ])("opens once the card is loaded (%s), naming the configured Hub, and drops the request once", (_name, registration) => {
    const request = landing();
    renderCard({ ...registration, hub_url: STORED }, request);

    expect(within(dialog()).getByText(`XTM One opens ${STORED} in a new tab so that you can connect this platform to it. Nothing is connected until you confirm there.`)).toBeInTheDocument();
    expect(within(dialog()).getByRole("button", { name: "Connect to XTM Hub" })).toBeEnabled();
    expect(request.consume).toHaveBeenCalledTimes(1);
  });

  it("names the default Hub when none is stored, and asks nothing twice across renders", () => {
    const request = landing();
    const { rerender } = renderCard(base, request);
    expect(within(dialog()).getByText(/XTM One opens https:\/\/hub\.example\.com in a new tab/)).toBeInTheDocument();

    rerender(<XtmHubExperienceCard landing={request} />);
    rerender(<XtmHubExperienceCard landing={request} />);
    expect(request.consume).toHaveBeenCalledTimes(1);
  });

  it("Confirm opens the Hub's register page in the named tab from that very click, and the handshake runs", () => {
    const { open } = openTab();
    renderCard({ ...base, hub_url: STORED }, landing());
    expect(open).not.toHaveBeenCalled();

    fireEvent.click(within(dialog()).getByRole("button", { name: "Connect to XTM Hub" }));
    // Checked with nothing awaited since the click: the tab opened inside the click, so the browser lets it.
    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(expect.any(String), "xtm-hub-registration");
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${STORED}/redirect/register-xtmone`);
    expect(url.searchParams.get("platform_id")).toBe("platform-1");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeInTheDocument();
  });

  it("Cancel opens nothing and connects nothing", () => {
    const { open } = openTab();
    renderCard(base, landing());

    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(open).not.toHaveBeenCalled();
    expect(registerMutate).not.toHaveBeenCalled();
    expect(button("Connect to XTM Hub")).toBeEnabled();
  });

  it("opens no dialog without a request, nor for a request the page did not make", () => {
    const { open } = openTab();
    renderCard(base);
    expect(screen.queryByRole("dialog")).toBeNull();
    cleanup();

    const request = { requested: false, consume: vi.fn() };
    renderCard(base, request);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(request.consume).not.toHaveBeenCalled();
    expect(open).not.toHaveBeenCalled();
  });

  it("opens no dialog while Connected, but still drops the request", () => {
    const request = landing();
    renderCard(connected, request);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(request.consume).toHaveBeenCalledTimes(1);
    expect(button("Disconnect from XTM Hub")).toBeEnabled();
  });

  it("opens no dialog on a trial platform, which gets no Connect, but still drops the request", () => {
    hub.xtmLicense = { valid: true, license_type: "trial" };
    const request = landing();
    renderCard(base, request);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(button("Connect to XTM Hub")).toBeNull();
    expect(request.consume).toHaveBeenCalledTimes(1);
  });

  it("waits for the check before it decides: no dialog and the request kept, then the dialog once it answered", () => {
    hub.check = { isPending: true, isFetching: true, error: null };
    const request = landing();
    const { rerender } = renderCard(base, request);
    expect(screen.getByText("Checking the XTM Hub connection...")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(request.consume).not.toHaveBeenCalled();

    hub.check = { isPending: false, isFetching: false, error: null };
    rerender(<XtmHubExperienceCard landing={request} />);
    expect(dialog()).toBeInTheDocument();
    expect(request.consume).toHaveBeenCalledTimes(1);
  });

  it("waits for the registration too", () => {
    const request = landing();
    const { rerender } = renderCard(undefined, request);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(request.consume).not.toHaveBeenCalled();

    hub.registration = base;
    rerender(<XtmHubExperienceCard landing={request} />);
    expect(dialog()).toBeInTheDocument();
  });

  it("opens even when the check failed, Confirm locked with the reason, and opens no tab", () => {
    hub.check = { isPending: false, isFetching: false, error: new Error("The XTM Hub check failed") };
    hub.hubReachable = false;
    const { open } = openTab();
    renderCard(base, landing());

    const confirm = within(dialog()).getByRole("button", { name: "Connect to XTM Hub" });
    expect(confirm).toBeDisabled();
    expect(within(dialog()).getByText("Connecting is unavailable until the XTM Hub can be reached.")).toBeInTheDocument();
    expect(within(dialog()).getByText("XTM One cannot reach the XTM Hub.")).toBeInTheDocument();
    fireEvent.click(confirm);
    expect(open).not.toHaveBeenCalled();
  });

  it.each([
    ["backend", { hubReachable: false, browser: "reachable" as const }, "XTM One cannot reach the XTM Hub."],
    ["browser", { hubReachable: true, browser: "unreachable" as const }, "Your browser cannot reach the XTM Hub."],
  ])("locks Confirm with the reason when the %s cannot reach the Hub", (_side, state, reason) => {
    hub.hubReachable = state.hubReachable;
    hub.browser = state.browser;
    const { open } = openTab();
    renderCard(base, landing());

    const confirm = within(dialog()).getByRole("button", { name: "Connect to XTM Hub" });
    expect(confirm).toBeDisabled();
    expect(within(dialog()).getByText(reason)).toBeInTheDocument();
    fireEvent.click(confirm);
    expect(open).not.toHaveBeenCalled();
  });

  it("locks Confirm for a stored address the registration rule refuses", () => {
    const { open } = openTab();
    renderCard({ ...base, hub_url: "http://hub.example.com" }, landing());

    const confirm = within(dialog()).getByRole("button", { name: "Connect to XTM Hub" });
    expect(confirm).toBeDisabled();
    // The reason is shown, and where to remove the registration.
    expect(within(dialog()).getByText("The XTM Hub address on record cannot be used for a connection.")).toBeInTheDocument();
    expect(
      within(dialog()).getByText("Use Forget locally on Settings > Platform to remove the registration, then connect again."),
    ).toBeInTheDocument();
    fireEvent.click(confirm);
    expect(open).not.toHaveBeenCalled();
  });

  it("shows no address reason when the address is fine", () => {
    renderCard({ ...base, hub_url: STORED }, landing());
    expect(within(dialog()).queryByText("The XTM Hub address on record cannot be used for a connection.")).toBeNull();
  });
});
