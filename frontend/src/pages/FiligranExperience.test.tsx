// Administration > Filigran Experience (#3594): the Enterprise Edition section
// with the license card (#3595), the XTM Hub section with the XTM Hub card (#3599,
// whose own tests cover its states and actions), and the route, which a flag
// off, an unanswered config and a deeper path must not let through.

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

// The XTM Hub card reads its registration, its reachability and the licence through these hooks (its own tests cover its flow).
const hub = vi.hoisted(() => ({
  registration: {
    status: "unregistered" as string,
    hub_url: null as string | null,
    default_hub_url: "https://hub.example.com",
    registered_at: null as string | null,
    last_check_at: null as string | null,
    last_check_result: null,
    connected_by_name: null as string | null,
    hub_organization_name: null as string | null,
    register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
  },
}));
vi.mock("@/hooks/api/useXtmHubApi", () => ({
  useXtmHubRegistration: () => ({ data: hub.registration }),
  useXtmHubRegistrationStatus: () => ({ data: { hub_reachable: true }, isFetching: false, isError: false, refetch: vi.fn() }),
  useRegisterXtmHub: () => ({ mutate: vi.fn(), isPending: false }),
  useForgetXtmHubRegistration: () => ({ mutate: vi.fn(), isPending: false }),
  useXtmHubCheckOnLoad: () => ({ isPending: false, isFetching: false, error: null }),
}));
vi.mock("@/hooks/useXtmHubBrowserReachable", () => ({ useXtmHubBrowserReachable: () => "reachable" }));
// The Enterprise Edition card reads the edition, the license and the stored-license facts (its own tests cover its flow).
const platform = vi.hoisted(() => ({
  edition: "community" as "enterprise" | "community" | "",
  license: null as unknown,
  agenticSource: "none",
  settings: { has_db_license: false, has_env_license: false },
}));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useEdition: () => platform.edition,
  usePlatformName: (fallback: string) => fallback,
  useXTMLicense: () => platform.license,
  useAgenticSource: () => platform.agenticSource,
}));
vi.mock("@/hooks/api/useAiAdoptionApi", () => ({
  usePlatformSettings: () => ({ data: platform.settings }),
  useUpdatePlatformSettings: () => ({ mutate: vi.fn(), isPending: false }),
}));

import { FeatureFlagGate } from "../App";
import FiligranExperience from "./FiligranExperience";

function renderPage(options: Parameters<typeof renderWithProviders>[1] = {}, route = "/filigran-experience") {
  return renderWithProviders(<MemoryRouter initialEntries={[route]}><FiligranExperience /></MemoryRouter>, options);
}

describe("FiligranExperience", () => {
  beforeEach(() => {
    hub.registration = {
      ...hub.registration,
      status: "unregistered",
      hub_url: null,
      registered_at: null,
      connected_by_name: null,
      hub_organization_name: null,
    };
    platform.edition = "community";
    platform.license = null;
    platform.agenticSource = "none";
    platform.settings = { has_db_license: false, has_env_license: false };
  });

  it("shows the heading, the Enterprise Edition card and the XTM Hub section", () => {
    renderPage();
    expect(screen.getByRole("heading", { level: 1, name: "Filigran Experience" })).toBeInTheDocument();
    const enterprise = screen.getByTestId("filigran-experience.enterprise-edition");
    expect(within(enterprise).getByRole("heading", { level: 2, name: "Enterprise Edition" })).toBeInTheDocument();
    expect(screen.getByTestId("filigran-experience.xtm-hub")).toHaveTextContent("XTM Hub");
  });

  it("shows Community Edition with its next steps when the platform says so", () => {
    renderPage();
    const enterprise = screen.getByTestId("filigran-experience.enterprise-edition");
    expect(within(enterprise).getByText("Community Edition")).toBeInTheDocument();
    expect(within(enterprise).getByRole("button", { name: "Install License" })).toBeInTheDocument();
    expect(within(enterprise).getByRole("button", { name: "Start free trial" })).toBeInTheDocument();
  });

  it("shows the real license state: edition, source, organization, type and expiration", () => {
    platform.edition = "enterprise";
    platform.agenticSource = "xtm_license";
    platform.settings = { has_db_license: true, has_env_license: false };
    platform.license = {
      valid: true, customer: "Acme Corp", license_type: "standard", expiration: "2027-06-15T00:00:00Z",
      expired: false, expiration_prevention: false, extra_expiration: false, extra_expiration_days: 0,
      agentic_quotas: { daily: null, monthly: null, yearly: null }, license_source: "database",
      sub_licenses: { opencti_ids: [], openaev_ids: [], opencrq_ids: [] },
    };
    renderPage();
    const enterprise = screen.getByTestId("filigran-experience.enterprise-edition");
    expect(within(enterprise).getByText("Activated")).toBeInTheDocument();
    expect(within(enterprise).getByText("Acme Corp")).toBeInTheDocument();
    expect(within(enterprise).getByText("standard")).toBeInTheDocument();
    expect(within(enterprise).getByText("Database")).toBeInTheDocument();
    expect(within(enterprise).getByText(/2027/)).toBeInTheDocument();
    expect(within(enterprise).getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(within(enterprise).queryByText("Community Edition")).not.toBeInTheDocument();
  });

  it("has no Enterprise Edition card in Copilot mode, which has no edition", () => {
    platform.edition = "";
    renderPage();
    expect(screen.queryByTestId("filigran-experience.enterprise-edition")).not.toBeInTheDocument();
    expect(screen.getByTestId("filigran-experience.xtm-hub")).toBeInTheDocument();
  });

  it("holds the XTM Hub card, not connected: the pitch and Connect, no token paste, with the Open XTM Hub link", () => {
    renderPage();
    const section = screen.getByTestId("filigran-experience.xtm-hub");
    expect(within(section).getByRole("heading", { level: 2, name: "XTM Hub" })).toBeInTheDocument();
    expect(within(section).getByText("Not connected")).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Connect to XTM Hub" })).toBeInTheDocument();
    expect(within(section).queryByText("Not registered")).not.toBeInTheDocument();
    expect(within(section).queryByText("The XTM Hub showed a platform token instead")).not.toBeInTheDocument();
    expect(within(section).queryByText("Platform token")).not.toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "Open XTM Hub" })).toHaveAttribute("href", "https://hub.example.com/");
  });

  it("shows an existing registration as Connected, and opens the Hub it was made with", () => {
    hub.registration = {
      ...hub.registration,
      status: "registered",
      hub_url: "https://hub.registered.example.com",
      registered_at: "2026-10-01T00:00:00Z",
      connected_by_name: "Ada Lovelace",
      hub_organization_name: "Acme Security",
    };
    renderPage();
    const section = screen.getByTestId("filigran-experience.xtm-hub");
    expect(within(section).getByText("Connected", { selector: "div" })).toBeInTheDocument();
    expect(within(section).getByText("Acme Security")).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Disconnect from XTM Hub" })).toBeInTheDocument();
    expect(within(section).queryByRole("button", { name: "Check now" })).not.toBeInTheDocument();
    expect(within(section).queryByRole("button", { name: "Connect to XTM Hub" })).not.toBeInTheDocument();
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
    expect(scrollIntoView).toHaveBeenCalled();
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
      expect(within(screen.getByTestId("filigran-experience.enterprise-edition")).getByRole("heading", { level: 2, name: title })).toBeInTheDocument();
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
