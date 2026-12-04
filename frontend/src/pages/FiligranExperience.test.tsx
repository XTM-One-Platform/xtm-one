// Administration > Filigran Experience (#3594): the Enterprise Edition section
// (empty), the XTM Hub section with the registration card moved there (#3596),
// and the route, which a flag off, an unanswered config and a deeper path must
// not let through.

import { Suspense } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { renderWithProviders } from "@/testing/providers";

const flag = vi.hoisted(() => ({ on: false, resolved: true, error: false }));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: (name: string) => name === "FILIGRAN_EXPERIENCE" && flag.on,
  useFeatureFlagResolved: (name: string) => ({
    enabled: name === "FILIGRAN_EXPERIENCE" && flag.on,
    isResolved: flag.resolved,
    isError: flag.error,
  }),
}));

// The registration card reads its registration and licence through these hooks (its own tests cover its flow).
const hub = vi.hoisted(() => ({
  registration: {
    status: "unregistered",
    hub_url: null as string | null,
    default_hub_url: "https://hub.example.com",
    registered_at: null as string | null,
    last_check_at: null as string | null,
    last_check_result: null,
    register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
  },
}));
vi.mock("@/hooks/api/useXtmHubApi", () => ({
  useXtmHubRegistration: () => ({ data: hub.registration }),
  useRegisterXtmHub: () => ({ mutate: vi.fn(), isPending: false }),
  useForgetXtmHubRegistration: () => ({ mutate: vi.fn(), isPending: false }),
  useCheckXtmHubRegistration: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useEdition: () => "community",
  usePlatformName: (fallback: string) => fallback,
  useXTMLicense: () => null,
}));

import { FeatureFlagGate } from "../App";
import FiligranExperience from "./FiligranExperience";

function renderPage(options: Parameters<typeof renderWithProviders>[1] = {}, route = "/filigran-experience") {
  return renderWithProviders(<MemoryRouter initialEntries={[route]}><FiligranExperience /></MemoryRouter>, options);
}

describe("FiligranExperience", () => {
  beforeEach(() => {
    hub.registration = { ...hub.registration, status: "unregistered", hub_url: null, registered_at: null };
  });

  it("shows the heading, an empty Enterprise Edition section and the XTM Hub section", () => {
    renderPage();
    expect(screen.getByRole("heading", { level: 1, name: "Filigran Experience" })).toBeInTheDocument();
    const enterprise = screen.getByTestId("filigran-experience.enterprise-edition");
    expect(enterprise).toHaveTextContent("Enterprise Edition");
    expect(within(enterprise).queryAllByRole("button")).toHaveLength(0);
    expect(screen.getByTestId("filigran-experience.xtm-hub")).toHaveTextContent("XTM Hub");
  });

  it("holds the XTM Hub registration card, token-paste fallback included, with its explanation and the Open XTM Hub link", () => {
    renderPage();
    const section = screen.getByTestId("filigran-experience.xtm-hub");
    expect(within(section).getByText("Not registered")).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Register on the XTM Hub" })).toBeInTheDocument();
    expect(within(section).getByText("The XTM Hub showed a platform token instead")).toBeInTheDocument();
    expect(within(section).getByText("The XTM Hub is Filigran's marketplace and community for cybersecurity resources.")).toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "Open XTM Hub" })).toHaveAttribute("href", "https://hub.example.com/");
  });

  it("shows an existing registration as it is, and opens the Hub it was made with", () => {
    hub.registration = { ...hub.registration, status: "registered", hub_url: "https://hub.registered.example.com", registered_at: "2026-10-01T00:00:00Z" };
    renderPage();
    const section = screen.getByTestId("filigran-experience.xtm-hub");
    expect(within(section).getByText("Registered", { selector: "div,span" })).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Check now" })).toBeInTheDocument();
    expect(within(section).queryByRole("button", { name: "Register on the XTM Hub" })).not.toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "Open XTM Hub" })).toHaveAttribute("href", "https://hub.registered.example.com/");
  });

  it("never links a Hub address that is not http(s): the default Hub instead", () => {
    hub.registration = { ...hub.registration, status: "registered", hub_url: "javascript:alert(1)" };
    renderPage();
    expect(screen.getByRole("link", { name: "Open XTM Hub" })).toHaveAttribute("href", "https://hub.example.com/");
  });

  it("scrolls to the XTM Hub card when opened on its anchor", () => {
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    renderPage({}, "/filigran-experience#xtm-hub");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toBe(document.getElementById("xtm-hub"));
    scrollIntoView.mockRestore();
  });

  it("is translated in every catalog", () => {
    for (const [locale, title, hubLink] of [
      ["fr", "Édition Enterprise", "Ouvrir le XTM Hub"],
      ["es", "Enterprise Edition", "Abrir XTM Hub"],
      ["ja", "Enterprise Edition", "XTM Hub を開く"],
    ]) {
      const { unmount } = renderPage({ locale });
      expect(screen.getByTestId("filigran-experience.enterprise-edition")).toHaveTextContent(title);
      expect(screen.getByRole("link", { name: hubLink })).toBeInTheDocument();
      unmount();
    }
  });
});

/**
 * The route, as App.tsx declares it: the path and the gate are read from its
 * source, so the test breaks if the route loses its gate or is made a prefix.
 */
const routeLine = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf8")
  .split("\n")
  .find((line) => line.includes('<Route path="/filigran-experience"'));

describe("the /filigran-experience route", () => {
  function drawRoute(path: string) {
    return renderWithProviders(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/" element={<div>home</div>} />
          <Route
            path="/filigran-experience"
            element={<FeatureFlagGate flag="FILIGRAN_EXPERIENCE"><Suspense fallback={null}><FiligranExperience /></Suspense></FeatureFlagGate>}
          />
          <Route path="*" element={<div>not found</div>} />
        </Routes>
      </MemoryRouter>,
    );
  }

  beforeEach(() => {
    flag.on = false;
    flag.resolved = true;
    flag.error = false;
  });

  it("is declared in App.tsx as an exact path, behind the flag gate, the XTM One mode guard and the admin guard", () => {
    expect(routeLine).toBeDefined();
    expect(routeLine).toContain('<FeatureFlagGate flag="FILIGRAN_EXPERIENCE">');
    expect(routeLine).toContain("<XtmOneRoute>");
    expect(routeLine).toContain("<AdminRoute>");
    expect(routeLine).not.toMatch(/path="\/filigran-experience[/*:]/);
  });

  it("opens the page while the flag is on", async () => {
    flag.on = true;
    drawRoute("/filigran-experience");
    expect(await screen.findByTestId("filigran-experience")).toBeInTheDocument();
  });

  it("redirects away while the flag is off", async () => {
    flag.on = false;
    drawRoute("/filigran-experience");
    expect(await screen.findByText("home")).toBeInTheDocument();
    expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
  });

  it("lets a deeper path fall to not-found, flag on or off, never to the page", async () => {
    for (const on of [true, false]) {
      flag.on = on;
      const { unmount } = drawRoute("/filigran-experience/a/b");
      expect(await screen.findByText("not found")).toBeInTheDocument();
      expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
      unmount();
    }
  });

  it("does not bounce a hard refresh before the config has answered", () => {
    flag.on = false;
    flag.resolved = false;
    drawRoute("/filigran-experience");
    expect(screen.queryByText("home")).not.toBeInTheDocument();
    expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
  });

  it("shows the error state, neither the page nor a redirect, when the config cannot be fetched", () => {
    flag.on = true;
    flag.error = true;
    drawRoute("/filigran-experience");
    expect(screen.getByText("Something went wrong")).toBeInTheDocument();
    expect(screen.queryByText("home")).not.toBeInTheDocument();
    expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
  });
});
