// CTEM > Cases > Configuration (#5131): the Exposure policy tab, moved from CTEM > Inventory (#1511, UX round 1 on
// #1540), and the Risk and response tab, moved from Settings. A reader sees the cards at rest and the page never meets
// an administrators-only route (B1); an administrator edits the policy thresholds from the policy card's own Edit (B2).
// The former Inventory path lands on the Exposure policy tab, the former Settings path on Risk and response.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import CtemInventory from "./CtemInventory";
import CtemCasesConfiguration, { RetiredRiskRedirect } from "./CtemCasesConfiguration";

const auth = vi.hoisted(() => ({ isAdmin: false, isLoading: false }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => auth }));
// CTEM pages run in XTM One mode only: Risk and response is drawn there.
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useIsXtmOne: () => true,
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

vi.mock("@/lib/commands/CommandsProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/commands/CommandsProvider")>()),
  useCommandSections: () => {},
}));

const get = vi.mocked(api.get);

/** The routes this page never reads for a reader: administrators-only, and the inventory's syncs and sources. */
const ADMIN_ONLY = [
  "/inventory/syncs",
  "/inventory/sources",
  "/organization/pirs",
  "/cases/ticket-behaviors/sync-options",
];
/** The administrators' user list (#5130): a reader resolves one name through the person directory. */
const USER_LIST = /^\/users(\?|$)/;

const PROFILE = {
  revision: 2,
  source: "form",
  updated_at: "2026-11-20T10:00:00Z",
  author_user_id: null,
  profile: {
    name: "Acme",
    sector: "Finance",
    sub_sector: "",
    regions: ["FR"],
    size: "",
    primary_assets: [],
    software: [],
    pir_ids: [],
    risk_appetite: { annual_loss_threshold: null, approval_threshold: null },
    loaded_hourly_rate: null,
    currency: "EUR",
  },
  missing_fields: [],
};

/** GET /ctem-cases/routing (#4963), read by the Ownership card of the Response tab (#5151). */
const ROUTING = { default_owner: "", seed: "", decide_groups: ["CTEM Operators"], open: 3, counts: { asset_group: 1, primary_asset: 0, default: 0, decider: 2, person: 0, other: 0 } };

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (!auth.isAdmin && (ADMIN_ONLY.some((route) => path.startsWith(route)) || USER_LIST.test(path))) {
      throw Object.assign(new Error("Admin privileges required"), { status: 403 });
    }
    if (path === "/organization") return PROFILE;
    if (path.startsWith("/ctem-cases/routing")) return ROUTING;
    if (path.startsWith("/users/directory?ids=")) return [{ id: "u-run-as", full_name: "Risk lead", email: "risk@acme.example" }];
    if (path === "/signals/attack-surface/providers") return { providers: ["shodan"] };
    if (path === "/organization/pirs") return { pirs: [], unavailable: null };
    if (path.startsWith("/inventory/syncs") || path.startsWith("/inventory/sources")) return [];
    // An object route answers an object, never the list default: the routing card reads its counts.
    if (path === "/ctem-cases/routing") return { default_owner: "", decide_groups: [], open: 0, counts: { asset_group: 0, primary_asset: 0, default: 0, decider: 0 } };
    if (path === "/inventory/asset-groups") return { items: [] };
    // #5258: the seeded, empty Default behaviour.
    if (path === "/cases/ticket-behaviors") {
      return { behaviors: [{ id: "d", key: "default", is_default: true, name: "", owner_group_id: null, owner_group_name: null, integration: "", project: "", repository_mode: "fixed", repository: "", sync: {}, configured: false, revision: 1, updated_at: null }] };
    }
    return [];
  });
});

function LocationProbe() {
  const location = useLocation();
  return <span data-testid="location-probe">{location.pathname + location.search}</span>;
}

function page(path = "/ctem/cases/configuration") {
  // As the app: a query error with no data on screen throws to the page's error boundary (main.tsx).
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, throwOnError: true }, mutations: { retry: false } } });
  return renderWithProviders(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/ctem/inventory/:tab?" element={<CtemInventory />} />
        <Route path="/ctem/cases/configuration/:tab?" element={<CtemCasesConfiguration />} />
        <Route path="/settings/organization/profile/risk" element={<RetiredRiskRedirect />} />
      </Routes>
      <LocationProbe />
    </MemoryRouter>,
    client,
  );
}

describe("CTEM > Cases > Configuration (#5131, #5151)", () => {
  it("draws three tabs, Exposure policy, Validation & Risk then Response, with Back to Cases (#5511)", async () => {
    auth.isAdmin = false;
    page();
    const tabs = await screen.findAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual(["Exposure policy", "Validation & Risk", "Response"]);
    expect(screen.getByRole("tab", { name: "Exposure policy" }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("button", { name: /Back to Cases/ })).toBeTruthy();
  });

  it("lands the former Inventory Exposure policy path on the Exposure policy tab, its card kept", async () => {
    page("/ctem/inventory/exposure?card=outside_lens");
    await waitFor(() => expect(screen.getByTestId("location-probe").textContent).toBe("/ctem/cases/configuration?card=outside_lens"));
    // The Inventory draws no Exposure policy tab any more.
    cleanup();
    page("/ctem/inventory");
    await screen.findAllByRole("tab");
    expect(screen.queryByRole("tab", { name: "Exposure policy" })).toBeNull();
  });

  it("lands the former Settings Risk and response path on Validation & Risk, and the ticket behaviours card on Response (#5151, #5258)", async () => {
    page("/settings/organization/profile/risk?card=risk_appetite");
    await waitFor(() => expect(screen.getByTestId("location-probe").textContent).toBe("/ctem/cases/configuration/validation-risk?card=risk_appetite"));
    cleanup();
    page("/settings/organization/profile/risk?card=ticketing_targets");
    await waitFor(() => expect(screen.getByTestId("location-probe").textContent).toBe("/ctem/cases/configuration/response?card=ticketing_targets"));
  });

  it("draws Ownership, Decision routing and Tickets behaviors on Response, read-only for a reader, no profile block (#5151, #5258)", async () => {
    auth.isAdmin = false;
    page("/ctem/cases/configuration/response");
    expect(await screen.findByTestId("ctem-case-routing")).toBeTruthy();
    expect(screen.getByTestId("ctem-decision-routing")).toBeTruthy();
    expect(await screen.findByText("Tickets behaviors")).toBeTruthy();
    expect(await screen.findByText("None: cases stay in XTM One")).toBeTruthy();
    // A reader gets neither Add nor a row action; no Organization profile header on this tab.
    expect(screen.queryByTestId("ctem-ticket-behaviors.add")).toBeNull();
    expect(screen.queryByTestId("ctem-ticket-behaviors.edit-default")).toBeNull();
    expect(screen.queryByTestId("settings.organization.overview")).toBeNull();
    expect(screen.getByText("None: the CTEM Operators decide")).toBeTruthy();
    // Risk appetite stays on Risk.
    expect(screen.queryByTestId("settings.organization.risk")).toBeNull();
    expect(screen.queryByTestId("ctem-decision-routing.edit")).toBeNull();
    const called = get.mock.calls.map(([path]) => String(path));
    expect(called.filter((path) => ADMIN_ONLY.some((route) => path.startsWith(route)))).toEqual([]);
  });

  it("asks before deleting a team behaviour and keeps a disabled Delete on the Default (UX r1 B1, B4 on #5262)", async () => {
    auth.isAdmin = true;
    const del = vi.mocked(api.delete);
    del.mockResolvedValue({ behaviors: [] });
    get.mockImplementation(async (path: string) => {
      if (path === "/cases/ticket-behaviors") {
        return {
          behaviors: [
            { id: "d", key: "default", is_default: true, name: "", owner_group_id: null, owner_group_name: null, integration: "", project: "", repository_mode: "fixed", repository: "", sync: {}, configured: false, revision: 1, updated_at: null },
            { id: "t", key: "team-red", is_default: false, name: "Red team", owner_group_id: "g1", owner_group_name: "Red team", integration: "", project: "", repository_mode: "fixed", repository: "", sync: {}, configured: false, revision: 1, updated_at: null },
          ],
        };
      }
      if (path.startsWith("/ctem-cases/routing")) return ROUTING;
      if (path === "/organization") return PROFILE;
      return [];
    });
    page("/ctem/cases/configuration/response");
    const defaultDelete = await screen.findByTestId("ctem-ticket-behaviors.delete-default");
    expect((defaultDelete as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(await screen.findByTestId("ctem-ticket-behaviors.delete-team-red"));
    const dialog = await screen.findByRole("alertdialog").catch(() => screen.findByRole("dialog"));
    expect(within(dialog).getByText("The cases of Red team will take the Default. This cannot be undone.")).toBeTruthy();
    expect(del).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(del).toHaveBeenCalledTimes(1));
    auth.isAdmin = false;
  });

  it("lands a ticketing link on the Tickets behaviors card and focuses it (UX r1 B6 on #5262)", async () => {
    auth.isAdmin = false;
    page("/ctem/cases/configuration/response?card=ticketing_targets");
    const card = await screen.findByTestId("ctem-ticket-behaviors");
    await waitFor(() => expect(document.activeElement).toBe(card));
  });

  it("keeps the Tickets behaviors table inside its card: fixed layout, a long cell ends with an ellipsis (lab 1080 fr/es/ja on #5262)", async () => {
    auth.isAdmin = false;
    page("/ctem/cases/configuration/response");
    const card = await screen.findByTestId("ctem-ticket-behaviors");
    await waitFor(() => expect(card.querySelector("table")?.getAttribute("data-layout")).toBe("fixed"));
  });

  it("draws Validation sample groups first, then Accepted risks, then Risk appetite and costs, with no Organization profile header (#5511)", async () => {
    auth.isAdmin = false;
    page("/ctem/cases/configuration/validation-risk");
    const panel = await screen.findByTestId("ctem-cases-configuration.panel-validation-risk");
    await screen.findByTestId("settings.organization.risk");
    const sample = within(panel).getByTestId("ctem-cases-configuration.validation-sample");
    const risks = await within(panel).findByTestId("settings.organization.accepted-risks");
    const risk = within(panel).getByTestId("settings.organization.risk");
    expect(sample.compareDocumentPosition(risks) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(risks.compareDocumentPosition(risk) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(risks).getByText("No accepted risk: every finding that passes the rules is ranked.")).toBeTruthy();
    expect(screen.queryByText("Organization profile")).toBeNull();
    // The former path segment is no tab: it reads as the first tab.
    cleanup();
    page("/ctem/cases/configuration/risk");
    expect(await screen.findByText("Owned domains and outside lens")).toBeTruthy();
    expect(screen.queryByTestId("ctem-cases-configuration.panel-validation-risk")).toBeNull();
  });

  it("shows a reader the Validation & Risk values read-only, never an administrators-only read", async () => {
    auth.isAdmin = false;
    page("/ctem/cases/configuration/validation-risk");
    expect(await screen.findByTestId("settings.organization.risk")).toBeTruthy();
    expect(screen.queryByTestId("ctem-cases-configuration.validation-sample.edit")).toBeNull();
    // No version line since the profile is one row (#5187).
    expect(screen.queryByText(/^Version \d+, saved/)).toBeNull();
    expect(screen.queryByTestId("settings.organization.edit")).toBeNull();
    expect(screen.queryByTestId("settings.organization.draft-open")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Edit/ })).toBeNull();
    expect(screen.queryByText("Admin privileges required")).toBeNull();
    const called = get.mock.calls.map(([path]) => String(path));
    expect(called.filter((path) => ADMIN_ONLY.some((route) => path.startsWith(route)))).toEqual([]);
    // A reader has no Edit: the cards state the fact, never an instruction to set a field (UX r2 B1 on #5142).
    // The ticket behaviour moved to Response (#5151).
    expect(screen.queryByText("Ticket behaviour")).toBeNull();
    expect(screen.getByText(/^Every amount below is in this currency\./)).toBeTruthy();
    expect(screen.queryByText(/Pick the currency first/)).toBeNull();
  });

  it("gives an administrator the profile's Edit inside the Risk appetite and costs card, the one action (#5187, #5511)", async () => {
    auth.isAdmin = true;
    page("/ctem/cases/configuration/validation-risk");
    const edit = await screen.findByTestId("settings.organization.edit");
    const card = screen.getByText("Risk appetite and costs").closest("[data-anchor='card']");
    expect(card?.contains(edit)).toBe(true);
    // Accepted risks keeps its own Edit, inside its own card (#5511).
    const risksEdit = await screen.findByTestId("settings.organization.edit-accepted_risks");
    expect(screen.getByTestId("settings.organization.accepted-risks").contains(risksEdit)).toBe(true);
    expect(screen.queryByTestId("settings.organization.draft-open")).toBeNull();
    auth.isAdmin = false;
  });
});

describe("CTEM > Cases > Configuration, Exposure policy tab", () => {
  it("shows a reader the three cards at rest and never reads an administrators-only route (UX r1 B1 on #1540)", async () => {
    auth.isAdmin = false;
    page();
    expect(await screen.findByText("Owned domains and outside lens")).toBeTruthy();
    expect(screen.getByText("Prioritization policy")).toBeTruthy();
    expect(screen.getByText("Evidence health")).toBeTruthy();
    // Accepted risks moved to Validation & Risk (#5511).
    expect(screen.queryByTestId("settings.organization.accepted-risks")).toBeNull();
    expect(screen.queryByText("Accepted risks")).toBeNull();
    expect(screen.queryByText("Admin privileges required")).toBeNull();
    const called = get.mock.calls.map(([path]) => String(path));
    expect(called.filter((path) => ADMIN_ONLY.some((route) => path.startsWith(route)))).toEqual([]);
    // No Edit for a reader, and no sentence pointing at one.
    expect(screen.queryByTestId("settings.organization.edit-prioritization_policy")).toBeNull();
    expect(screen.queryByText(/Edit to start from the recommended policy/)).toBeNull();
  });

  it("renders for a CTEM viewer whose evidence health pass runs as a named user, the name read from the directory (#5130)", async () => {
    auth.isAdmin = false;
    const before = PROFILE.profile as Record<string, unknown>;
    PROFILE.profile = { ...PROFILE.profile, evidence_health: { enabled: true, integration: "", run_as_user_id: "u-run-as" } } as typeof PROFILE.profile;
    try {
      page();
      expect(await screen.findByText("Evidence health")).toBeTruthy();
      expect(screen.queryByText("Failed to load this section")).toBeNull();
      const called = get.mock.calls.map(([path]) => String(path));
      // Never the administrators' user list: the one id goes through the person directory.
      expect(called.filter((path) => USER_LIST.test(path))).toEqual([]);
      expect(called.some((path) => path.startsWith("/users/directory?ids=u-run-as"))).toBe(true);
    } finally {
      PROFILE.profile = before as typeof PROFILE.profile;
    }
  });

  it("opens the policy thresholds from the policy card's own Edit for an administrator (UX r1 B2 on #1540)", async () => {
    auth.isAdmin = true;
    page();
    const card = await screen.findByTestId("settings.organization.prioritization-policy");
    fireEvent.click(await within(card).findByTestId("settings.organization.edit-prioritization_policy"));
    expect(within(card).getByLabelText(/CVSS minimum/)).toBeTruthy();
    expect(within(card).getByRole("button", { name: "Use the recommended policy" })).toBeTruthy();
    auth.isAdmin = false;
  });
});
