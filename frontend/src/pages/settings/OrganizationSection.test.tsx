// Settings > Organization (#8987): the profile every agent reads, its missing fields, the save and the OpenCRQ check.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { OrganizationContextResponse } from "@/hooks/api/useOrganizationContextApi";
import { PRIMARY_ASSET_WIDTHS, OrganizationSection } from "./OrganizationSection";
import { RISK_TAB_CARDS } from "@/lib/organization-profile-tabs";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useIsXtmOne: () => xtmOneMode,
}));

// The tab bar registers palette commands (DetailTabs); the palette is not under test here.
vi.mock("@/lib/commands/CommandsProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/commands/CommandsProvider")>()),
  useCommandSections: () => {},
}));

/** Writes the router's current path, so a test reads where a link went. */
function LocationProbe() {
  const location = useLocation();
  return <span data-testid="location-probe">{location.pathname + location.search}</span>;
}
// XTM One mode by default: Copilot mode keeps the Identity card alone (#1690), its own tests set it false.
let xtmOneMode = true;
beforeEach(() => {
  xtmOneMode = true;
});

/** The cards CTEM > Inventory mounts in place of the three tabs that left Settings (#1178, #1690). */
const INVENTORY_CARDS = {
  business: ["primary_assets", "shipped_products", "tracked_organizations"],
  technology: ["software"],
  exposure: ["prioritization_policy", "outside_lens", "evidence_health"],
} as const;
/**
 * Renders the page on one of its tabs (#12329); none is the first tab. The Technology and Exposure cards render
 * as CTEM > Inventory mounts them (#1178), since Settings no longer draws them.
 */
function renderPage(tab?: string) {
  const embedded = tab === "business" || tab === "technology" || tab === "exposure" ? INVENTORY_CARDS[tab] : null;
  // Risk and response is the tab of CTEM > Cases > Configuration since #5131: the profile form's header with its cards.
  if (tab === "risk") {
    return renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/cases/configuration/validation-risk"]}>
        <OrganizationSection embed={{ cards: RISK_TAB_CARDS, header: true }} />
        <LocationProbe />
      </MemoryRouter>,
    );
  }
  return renderWithProviders(
    <MemoryRouter initialEntries={[embedded ? "/ctem/inventory" : tab ? `/settings/organization/profile/${tab}` : "/settings/organization"]}>
      <OrganizationSection embed={embedded ? { cards: embedded } : undefined} />
      <LocationProbe />
    </MemoryRouter>,
  );
}

const get = vi.mocked(api.get);
const put = vi.mocked(api.put);
const patch = vi.mocked(api.patch);
const post = vi.mocked(api.post);

const CONTEXT: OrganizationContextResponse = {
  revision: 3,
  source: "form",
  updated_at: "2026-11-05T10:00:00Z",
  author_user_id: null,
  profile: {
    name: "Acme",
    sector: "Finance",
    sub_sector: "",
    regions: ["FR"],
    size: "",
    primary_assets: [{ name: "Payments", business_service: "Cards", owner: "CISO", criticality: "critical" }],
    software: [],
    pir_ids: [],
    risk_appetite: { annual_loss_threshold: null, approval_threshold: null },
    loaded_hourly_rate: null,
    currency: "EUR",
  },
  missing_fields: ["size", "pir_ids", "loaded_hourly_rate"],
};

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/organization") return CONTEXT;
    if (path === "/organizations") return [];
    if (path === "/integrations") return [];
    if (path === "/organization/pirs") return { pirs: [{ id: "pir-1", name: "Ransomware on energy" }], unavailable: null };
    if (path === "/inventory/import/sources") return { sections: [] };
    if (path === "/signals/attack-surface/providers") return { providers: ["shodan"] };
    // The Sources and syncs table of the Knowledge and sources tab (#1276).
    if (path.startsWith("/inventory/syncs") || path.startsWith("/inventory/sources")) return [];
    throw new Error(`unexpected GET ${path}`);
  });
});

describe("OrganizationSection primary asset widths at 1080 (#1174 UX r2 B1 and B2)", () => {
  // The primary assets table measures 810 px in its 72rem card at 1080; Assets and Source step aside there.
  const TABLE_AT_1080 = 810;
  it("leaves Business service and Owner at least 120 px each in edit mode", () => {
    const fixed = PRIMARY_ASSET_WIDTHS.select + PRIMARY_ASSET_WIDTHS.name + PRIMARY_ASSET_WIDTHS.criticality + PRIMARY_ASSET_WIDTHS.actions;
    expect((TABLE_AT_1080 - fixed) / 2).toBeGreaterThanOrEqual(120);
  });
  it("leaves Business service room for its header in read mode", () => {
    const fixed = PRIMARY_ASSET_WIDTHS.select + PRIMARY_ASSET_WIDTHS.name + PRIMARY_ASSET_WIDTHS.criticality;
    // "Business service" is 94 px of text, plus 24 px of padding and the sort mark.
    expect((TABLE_AT_1080 - fixed) / 2).toBeGreaterThanOrEqual(94 + 24 + 16);
  });
});

describe("OrganizationSection without reader rows (#1878)", () => {
  it("shows no Used by or Read by agents row on any card, in read mode or in edit, and never asks who reads the profile", async () => {
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    expect((await screen.findByTestId("settings.organization.identity")).textContent).toContain("Acme");
    expect(screen.queryByText("Used by")).toBeNull();
    expect(screen.queryByText("Read by agents")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    expect(await screen.findByTestId("settings.save-bar")).toBeTruthy();
    expect(screen.queryByText("Used by")).toBeNull();
    expect(get.mock.calls.map(([path]) => path)).not.toContain("/inventory/readers");
  });
});

describe("OrganizationSection identity header and threshold previews (#9173 S2)", () => {
  const withProfile = (profile: Partial<OrganizationContextResponse["profile"]>) =>
    get.mockImplementation(async (path: string) => {
      if (path === "/organization") return { ...CONTEXT, profile: { ...CONTEXT.profile, ...profile } };
      if (path === "/organizations" || path === "/integrations") return [];
      if (path === "/organization/pirs") return { pirs: [], unavailable: null };
      throw new Error(`unexpected GET ${path}`);
    });

  it("reads the identity as tiles at rest, never as disabled fields, and turns into the form on Edit (#10855)", async () => {
    withProfile({ sub_sector: "Retail banking", size: "251-1000", regions: ["FR", "US"] });
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    const identity = await screen.findByTestId("settings.organization.identity");
    expect(identity.textContent).toContain("Acme");
    expect(identity.textContent).toContain("Retail banking");
    expect(identity.textContent).toContain("251-1000 employees");
    const regions = within(identity).getByRole("list", { name: "Regions of operation" });
    expect(within(regions).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["France", "United States"]);
    // Real flags: an SVG named after the country, never a regional-indicator emoji.
    expect(within(regions).getByRole("img", { name: "France" }).tagName.toLowerCase()).toBe("svg");
    expect(identity.textContent).not.toMatch(/\p{Regional_Indicator}/u);
    // Nothing disabled at rest on the page.
    expect(document.querySelectorAll("input:disabled, textarea:disabled, select:disabled, button[role=combobox]:disabled")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    await waitFor(() => expect(screen.queryByTestId("settings.organization.identity")).toBeNull());
    expect(screen.getByLabelText("Organization name")).not.toBeDisabled();
  });

  it("reads an empty part as Not set, never leaves it blank", async () => {
    withProfile({ name: "", sector: "", size: "", regions: [] });
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    const identity = await screen.findByTestId("settings.organization.identity");
    expect(within(identity).getAllByText("Not set").length).toBeGreaterThanOrEqual(4);
  });

  it("shows eight regions, then +N more in place", async () => {
    withProfile({ regions: ["FR", "US", "AU", "SA", "GB", "SG", "JP", "DE", "ES", "IT"] });
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    const identity = await screen.findByTestId("settings.organization.identity");
    const regions = within(identity).getByRole("list", { name: "Regions of operation" });
    expect(within(regions).getAllByRole("img")).toHaveLength(8);
    fireEvent.click(within(identity).getByRole("button", { name: "+2 more" }));
    expect(within(regions).getAllByRole("img")).toHaveLength(10);
    expect(within(identity).getByRole("button", { name: "Show fewer" })).toHaveAttribute("aria-expanded", "true");
  });

  it("reads an amount with its unit and currency as text", async () => {
    withProfile({ currency: "", risk_appetite: { annual_loss_threshold: 250000, approval_threshold: null } });
    renderPage("risk");
    const tile = await screen.findByTestId("settings.organization.read.annual_loss_threshold");
    expect(tile.textContent).toContain("250,000 per year, currency not set");
    expect(screen.getByTestId("settings.organization.read.approval_threshold").textContent).toContain("Not set");
  });

  it("says what each saved threshold does, in the profile currency, in read mode only", async () => {
    withProfile({ risk_appetite: { annual_loss_threshold: 250000, approval_threshold: 1000000 } });
    renderPage("risk");
    expect(await screen.findByText(/Scenarios above .*250,000.* per year are ranked first/)).toBeTruthy();
    expect(screen.getByText(/Scenarios above .*1,000,000.* per year are flagged for approval/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    await waitFor(() => expect(screen.queryByText(/per year are ranked first/)).toBeNull());
  });
});

describe("OrganizationSection panels (#12329, #1690)", () => {
  it("draws the organization profile alone in Settings, with no tab bar; Risk and response lives on CTEM > Cases (#5131)", async () => {
    renderPage();
    const panel = await screen.findByTestId("settings.organization.panel-organization");
    // One tab left (Sam, 12 Dec 2026): no tab bar.
    expect(screen.queryAllByRole("tab")).toHaveLength(0);
    expect(screen.queryByTestId("settings.organization.tabs")).toBeNull();
    expect(screen.queryByTestId("settings.organization.panel-risk")).toBeNull();
    // Organization: the identity, the enterprise knowledge and the agents' context (#1975: no Knowledge and sources page).
    expect(within(panel).getByTestId("settings.organization.identity")).toBeTruthy();
    expect(within(panel).getByTestId("settings.organization.enterprise-knowledge")).toBeTruthy();
    expect(within(panel).getByTestId("settings.organization.injection")).toBeTruthy();
    // No page header (#5929): no title, no bubble; the whole form's Edit sits in the Identity card header.
    expect(screen.queryByText("Organization profile")).toBeNull();
    expect(screen.queryByRole("button", { name: "About the organization profile" })).toBeNull();
    const identityCard = within(panel).getByTestId("settings.organization.identity").closest(`[id$="-identity"]`) as HTMLElement;
    expect(within(identityCard).getByTestId("settings.organization.edit")).toBeTruthy();
    expect(within(panel).queryByTestId(`settings.organization.risk-appetite`)).toBeNull();
    expect(screen.queryByTestId("settings.organization.knowledge")).toBeNull();
    expect(screen.queryByRole("button", { name: /Back to Organization Profile/ })).toBeNull();
    expect(screen.queryByTestId("settings.organization.primary-assets")).toBeNull();
    expect(screen.queryByTestId("settings.organizations")).toBeNull();
  });

  it("draws the risk appetite, the case sync, the rates and the PIR details on Risk and response (#1975, #5131)", async () => {
    renderPage("risk");
    const panel = await screen.findByTestId("settings.organization.panel-risk");
    expect(within(panel).getByRole("heading", { name: /Risk appetite/ })).toBeTruthy();
    // An administrator keeps the instruction; a reader reads the fact alone (UX r2 B1 on #5142).
    expect(within(panel).getByText(/^Pick the currency first/)).toBeTruthy();
    expect(screen.queryByTestId("settings.organization.panel-organization")).toBeNull();
    expect(screen.queryByTestId("settings.organization.enterprise-knowledge")).toBeNull();
    // No profile header on CTEM > Cases > Configuration (#5511): the form's Edit sits in the Risk appetite and costs card.
    expect(within(panel).getByTestId("settings.organization.edit")).toBeTruthy();
    expect(screen.queryByText("Organization profile")).toBeNull();
  });

  it("reads Risk and response with no write action for a reader: no Edit, no Draft (#5131)", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/cases/configuration/validation-risk"]}>
        <OrganizationSection embed={{ cards: RISK_TAB_CARDS, readOnly: true, header: true }} />
      </MemoryRouter>,
    );
    const panel = await screen.findByTestId("settings.organization.panel-risk");
    expect(within(panel).getByTestId("settings.organization.risk")).toBeTruthy();
    expect(screen.queryByTestId("settings.organization.edit")).toBeNull();
    expect(screen.queryByTestId("settings.organization.draft-open")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Edit/ })).toBeNull();
    // No fields-not-filled row, chip or onboarding button for a reader (UX r1 B3 on #5142).
    expect(screen.queryByTestId("settings.organization.overview")).toBeNull();
    expect(screen.queryByTestId("settings.organization.missing")).toBeNull();
    expect(screen.queryByTestId("settings.organization.continue-onboarding")).toBeNull();
    // A reader has no Edit: the cards state the fact, never an instruction to set a field (UX r2 B1 on #5142).
    expect(within(panel).getByText(/^Every amount below is in this currency\./)).toBeTruthy();
    expect(within(panel).queryByText(/Pick the currency first/)).toBeNull();
    expect(within(panel).queryByText(/Set the ticketing integration and project/)).toBeNull();
    // Never an administrators-only read for a reader: the Jira options.
    expect(get).not.toHaveBeenCalledWith(expect.stringMatching(/^\/cases\/ticketing\/sync-options/));
  });

  it("mounts only the cards an embedding page names, with no header, tab bar or Sources panel (#1178)", async () => {
    renderPage("exposure");
    expect(await screen.findByTestId("settings.organization.panel-exposure")).toBeTruthy();
    expect(screen.queryAllByRole("tab")).toHaveLength(0);
    // The asset and group tables live on the Inventory row APIs, never in the profile cards (#1752 slice 3b).
    expect(screen.queryByTestId("settings.organization.assets-exposure")).toBeNull();
    expect(screen.queryByTestId("settings.organization.tech-stack")).toBeNull();
    expect(screen.queryByTestId("settings.organization.primary-assets")).toBeNull();
  });

  it("mounts the three Business cards on CTEM > Inventory, never folding (#1690)", async () => {
    renderPage("business");
    expect(await screen.findByTestId("settings.organization.primary-assets")).toBeTruthy();
    expect(screen.getByTestId("settings.organization.shipped-products")).toBeTruthy();
    expect(screen.getByTestId("settings.organizations")).toBeTruthy();
    expect(screen.queryByTestId("settings.organization.identity")).toBeNull();
    expect(screen.queryAllByRole("button", { name: /^(Collapse|Expand)/ })).toHaveLength(0);
  });

  it("reads the Business cards with no write action for a reader (#1690)", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/inventory/business"]}>
        <OrganizationSection embed={{ cards: INVENTORY_CARDS.business, readOnly: true }} />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId("settings.organization.primary-assets")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Edit/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Check against OpenCRQ/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Restore from a past version/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Add an organization/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Draft with AI/ })).toBeNull();
  });

  it("reads a former Business, Technology or Exposure tab path as an unknown tab, with no redirect (#797)", async () => {
    for (const path of ["/settings/organization/profile/business", "/settings/organization/profile/technology", "/settings/organization/profile/exposure?card=software"]) {
      const view = renderWithProviders(
        <MemoryRouter initialEntries={[path]}>
          <OrganizationSection />
        </MemoryRouter>,
      );
      expect(await screen.findByTestId("settings.organization.identity")).toBeTruthy();
      expect(screen.queryByTestId("settings.organization.primary-assets")).toBeNull();
      expect(screen.queryByTestId("settings.organization.tech-stack")).toBeNull();
      view.unmount();
    }
  });

  it("keeps Identity alone and no fields banner in Copilot mode (#1690)", async () => {
    xtmOneMode = false;
    renderPage();
    expect(await screen.findByTestId("settings.organization.identity")).toBeTruthy();
    expect(screen.queryByText("Risk appetite and costs")).toBeNull();
    expect(screen.queryByText("Ticketing and intelligence")).toBeNull();
    expect(screen.queryByTestId("settings.organization.missing")).toBeNull();
    expect(screen.queryByTestId("settings.organization.overview")).toBeNull();
  });

  it("lists only the missing fields Settings draws, and a refused Save focuses the bad field", async () => {
    renderPage("risk");
    const missing = await screen.findByTestId("settings.organization.missing");
    expect(missing.textContent).toContain("Loaded hourly rate");
    expect(missing.textContent).not.toContain("Primary assets");
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Loaded hourly rate" }), { target: { value: "abc" } });
    fireEvent.click(within(await screen.findByTestId("settings.save-bar")).getByRole("button", { name: "Save" }));
    const rate = await screen.findByRole("textbox", { name: "Loaded hourly rate" });
    await waitFor(() => expect(document.activeElement).toBe(rate));
    expect(put).not.toHaveBeenCalled();
  });
});

describe("OrganizationSection", () => {
  it("names the fields not filled, as the agents report them, each on its tab (#1975)", async () => {
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    expect((await screen.findByTestId("settings.organization.identity")).textContent).toContain("Acme");
    // size is an Identity field: its chip is on the Organization tab, the loaded hourly rate's on Risk and response.
    expect((await screen.findByTestId("settings.organization.missing")).textContent).not.toContain("Loaded hourly rate");
    cleanup();
    renderPage("risk");
    const missing = await screen.findByTestId("settings.organization.missing");
    // The PIR list is reported on CTEM > Inventory with the Prioritization policy (#1889), never on Settings.
    expect(missing.textContent).not.toContain("Priority intelligence requirements (PIRs)");
    expect(missing.textContent).toContain("Loaded hourly rate");
  });

  it("counts and lists only the fields of its own cards on the Risk tab (#5151, UX r1 B1 on #5195; #5258: no profile field on Response)", async () => {
    get.mockImplementation(async (path: string) =>
      path === "/organization" ? { ...CONTEXT, missing_fields: ["size", "loaded_hourly_rate", "currency"] } : [],
    );
    renderPage("risk");
    const riskOverview = await screen.findByTestId("settings.organization.overview");
    expect(riskOverview.textContent).toContain("2 fields not filled on this page");
    const riskMissing = screen.getByTestId("settings.organization.missing");
    expect(riskMissing.textContent).toContain("Loaded hourly rate");
    expect(riskMissing.textContent).not.toContain("Ticketing");
    expect(screen.queryByTestId("settings.organization.overview-response")).toBeNull();
  });

  it("names the other page's missing count as a link to where it lives, with no tab bar marker (#5131, UX r1 B2 on #5142)", async () => {
    renderPage("risk");
    await screen.findByTestId("settings.organization.overview");
    // size on Organization, loaded_hourly_rate on Risk and response: the row counts this page and links the other.
    const other = screen.getByTestId("settings.organization.overview-organization");
    expect(other.textContent).toBe("1 more on Settings > Organization > Profile");
    expect(other.getAttribute("href")).toBe("/settings/organization");
    expect(screen.queryByTestId("settings.organization.tab-organization-missing")).toBeNull();
    expect(screen.queryByTestId("settings.organization.tab-risk-missing")).toBeNull();
  });

  it("shows the primary assets on CTEM > Inventory with no Used by row above them (#1690, #1878)", async () => {
    renderPage("business");
    expect(await screen.findByText("Payments")).toBeTruthy();
    expect(screen.queryByText("Used by")).toBeNull();
  });

  it("counts the fields not filled Settings draws and opens the form on a missing field (#9173 S1c, #1690)", async () => {
    renderPage("risk");
    const overview = await screen.findByTestId("settings.organization.overview");
    // loaded_hourly_rate here, size on Organization; pir_ids is reported on CTEM > Inventory with the Prioritization
    // policy (#1889). The row counts this tab and names the other one (UX r1 B1 on #1984).
    // The first sentence ends before the other tab's count (UX r2 B1 on #1984).
    expect(overview.textContent).toContain("1 field not filled on this page, reported by every agent that needs it. 1 more on Settings > Organization > Profile");
    expect(screen.getByTestId("settings.organization.overview-organization").textContent).toContain("1 more on Settings > Organization > Profile");
    expect(screen.queryByTestId("settings.save-bar")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Loaded hourly rate" }));
    const rate = await screen.findByRole("textbox", { name: "Loaded hourly rate" });
    await waitFor(() => expect(document.activeElement).toBe(rate));
    expect(rate).not.toBeDisabled();
    expect(screen.getByTestId("settings.save-bar")).toBeTruthy();
  });

  it("lists the shipped products on the Business tab, empty and filled, and marks a repository that is not owner/name (#1432)", async () => {
    renderPage("business");
    const card = await screen.findByTestId("settings.organization.shipped-products");
    expect(card.textContent).toContain("No shipped product yet");
    cleanup();
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) =>
      path === "/organization"
        ? { ...CONTEXT, profile: { ...CONTEXT.profile, shipped_products: [{ product: "Acme Server", vendor: "Acme", cpe: "", repositories: ["acme/server"] }] } }
        : base(path),
    );
    renderPage("business");
    expect(await screen.findByText("acme/server")).toBeTruthy();
    expect(screen.getAllByTestId("settings.organization.shipped-row")).toHaveLength(1);
    fireEvent.click(screen.getByTestId("settings.organization.edit-shipped_products"));
    fireEvent.click(await screen.findByRole("button", { name: /Add a shipped product/ }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Product" }), { target: { value: "Acme Agent" } });
    const repos = screen.getByRole("textbox", { name: "Source repositories" });
    fireEvent.change(repos, { target: { value: "agent" } });
    fireEvent.keyDown(repos, { key: "Enter" });
    // Not owner/name: the field is marked and the row counts as needing attention.
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Source repositories" }).getAttribute("aria-invalid")).toBe("true"));
  });

  it("refuses a shipped product with a repository that is not owner/name inline: nothing sent, no toast, the field focused (#1483 UX r1 B1)", async () => {
    renderPage("business");
    fireEvent.click(await screen.findByTestId("settings.organization.edit-shipped_products"));
    fireEvent.click(await screen.findByRole("button", { name: /Add a shipped product/ }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Product" }), { target: { value: "Acme Agent" } });
    const repos = screen.getByRole("textbox", { name: "Source repositories" });
    fireEvent.change(repos, { target: { value: "not a repo" } });
    fireEvent.keyDown(repos, { key: "Enter" });
    fireEvent.click(within(await screen.findByTestId("settings.organization.list-save-bar")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Source repositories" })));
    expect(screen.getByRole("textbox", { name: "Source repositories" }).getAttribute("aria-invalid")).toBe("true");
    expect(put).not.toHaveBeenCalled();
    expect(screen.queryByText("The organization profile was not saved")).toBeNull();
  });

  it("lists the primary assets in a table with column headers", async () => {
    renderPage("business");
    await screen.findByText("Payments");
    expect(screen.getByRole("columnheader", { name: "Business service" })).toBeTruthy();
    expect(screen.getAllByTestId("settings.organization.primary-asset-row")).toHaveLength(1);
    // The row opens the primary asset's page, by name (#1980 S2).
    fireEvent.click(screen.getByTestId("settings.organization.primary-asset-row"));
    expect(screen.getByTestId("location-probe").textContent).toMatch(/^\/ctem\/inventory\/primary-assets\/[^/?]+$/);
  });

  it("keeps a list card on CTEM > Inventory always expanded, its count in the header (#1690, Sam 24 Nov 2026)", async () => {
    for (const tab of ["business", "technology"]) {
      const view = renderPage(tab);
      await waitFor(() => expect(screen.getAllByTestId("settings.card-count").length).toBeGreaterThan(0));
      expect(screen.queryAllByTestId("settings.card-collapse")).toHaveLength(0);
      view.unmount();
    }
    renderPage("business");
    const card = await screen.findByTestId("settings.organization.primary-assets");
    expect(within(card).getByTestId("settings.card-count").textContent).toBe("1");
    expect(within(card).getAllByTestId("settings.organization.primary-asset-row")).toHaveLength(1);
  });

  it("reads the row tables as text and edits them as fields; an empty value reads Not set, never a placeholder (UX r1 B1, B2 on #10804)", async () => {
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) =>
      path === "/organization" ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: [{ product: "CrowdStrike Falcon", vendor: "CrowdStrike", cpe: "" }] } } : base(path),
    );
    renderPage("business");
    const row = await screen.findByTestId("settings.organization.primary-asset-row");
    expect(within(row).getByText("Payments")).toBeTruthy();
    expect(within(row).getByText(/^Critical/)).toBeTruthy();
    expect(within(row).queryByRole("textbox")).toBeNull();
    expect(within(row).queryByRole("combobox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Edit Primary assets/ }));
    // In edit a row still reads as text until opened (#12256): one row of fields at a time.
    const pa = await screen.findByTestId("settings.organization.primary-asset-row");
    await waitFor(() => expect(within(pa).queryByRole("textbox")).toBeNull());
    fireEvent.click(within(screen.getByTestId("settings.organization.primary-asset-row")).getByText("Payments"));
    expect(await screen.findByDisplayValue("Payments")).toBeTruthy();
    expect(screen.getAllByRole("combobox", { name: "Criticality" })).toHaveLength(1);
  });

  it("reads the software rows as text on CTEM > Inventory and edits a row as fields (#1178)", async () => {
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) =>
      path === "/organization" ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: [{ product: "CrowdStrike Falcon", vendor: "CrowdStrike", cpe: "" }] } } : base(path),
    );
    renderPage("technology");
    const tech = (await screen.findByText("CrowdStrike Falcon")).closest("tr")!;
    // CPE and Version (CTEM-11, #928) are both empty: each reads Not set.
    expect(within(tech).getAllByText("Not set")).toHaveLength(2);
    expect(within(tech).queryByRole("textbox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Edit Software/ }));
    fireEvent.click(await screen.findByText("CrowdStrike Falcon"));
    expect(await screen.findByRole("textbox", { name: "CPE (optional)" })).toBeTruthy();
  });

  it("bounds the columns so a long name is cut inside the card, in read mode and while editing (UX r2 B2 on #10804, UX r1 B2 on #12261)", async () => {
    const long = "Customer identity and payments platform for every retail and corporate banking region";
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) =>
      path === "/organization"
        ? { ...CONTEXT, profile: { ...CONTEXT.profile, primary_assets: [{ name: long, business_service: "", owner: "", criticality: "critical" }] } }
        : base(path),
    );
    renderPage("business");
    const row = await screen.findByTestId("settings.organization.primary-asset-row");
    const table = row.closest("table")!;
    expect(table.dataset.layout).toBe("fixed");
    expect(within(table).getByRole("columnheader", { name: /Primary asset/ }).style.width).toBe("240px");
    expect(within(table).getByRole("columnheader", { name: /Criticality/ }).style.width).toBe("120px");
    // OpenCRQ has no column of its own: the Source column names it (#5263).
    expect(within(table).queryByRole("columnheader", { name: /OpenCRQ/ })).toBeNull();
    expect(within(row).getByText(long)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Edit Primary assets/ }));
    // The editor keeps the read widths, so the Actions column never leaves the card (#12261 UX r1 B2; was: auto).
    await screen.findAllByTestId("settings.organization.list-editor");
    const editTable = screen.getByTestId("settings.organization.primary-asset-row").closest("table")!;
    expect(editTable.dataset.layout).toBe("fixed");
    expect(within(editTable).getByRole("columnheader", { name: /Primary asset/ }).style.width).toBe("240px");
    fireEvent.click(within(screen.getByTestId("settings.organization.primary-asset-row")).getByText(long));
    await screen.findByDisplayValue(long);
  });

  it("reads the stored links of a primary asset as a count in the Assets column, a synced link included (#1978 S2)", async () => {
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) => {
      if (path === "/organization")
        return {
          ...CONTEXT,
          profile: {
            ...CONTEXT.profile,
            primary_assets: [
              { name: "Employee  Workstations", business_service: "", owner: "", criticality: "high", source: "opencrq", external_id: "pa-1" },
              { name: "Payments", business_service: "", owner: "", criticality: "critical", asset_names: ["pay-db"] },
              { name: "Laptops", business_service: "", owner: "", criticality: "high", source: "opencrq", external_id: "pa-2" },
            ],
          },
        };
      if (path === "/inventory/primary-assets/link-counts")
        return { items: { "employee workstations": { total: 263, manual: 0, opencrq: 263, rule: 0 }, payments: { total: 1, manual: 1, opencrq: 0, rule: 0 }, laptops: { total: 1234, manual: 0, opencrq: 1234, rule: 0 } } };
      return base(path);
    });
    renderPage("business");
    // A sync writes links, never asset_names: the row reads their count, never "Not set" (#1978 cause 4).
    expect(await screen.findByText("263 linked assets")).toBeTruthy();
    // The names typed by hand stay as they are while they are all the links.
    expect(screen.getByText("pay-db")).toBeTruthy();
    // From 1,000 the count is compact, never the grouped full number (UX r1 B1 on #2000).
    expect(screen.getByText("1.2K linked assets")).toBeTruthy();
    expect(screen.queryByText("1,234 linked assets")).toBeNull();
    // Its exact value is on the tooltip (#6629).
    await userEvent.setup().hover(screen.getByText("1.2K linked assets"));
    expect((await screen.findByRole("tooltip")).textContent).toBe("1,234");
  });

  it("edits one list card alone, counts its changes, undoes a removal and patches that list alone (#12256, #1752)", async () => {
    const base = get.getMockImplementation()!;
    const tech = Array.from({ length: 150 }, (_, i) => ({ product: `Product ${String(i).padStart(3, "0")}`, vendor: i === 7 ? "" : "Vendor", cpe: "" }));
    get.mockImplementation(async (path: string) => (path === "/organization" ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: tech } } : base(path)));
    patch.mockResolvedValue({ ...CONTEXT, revision: 4 });
    renderPage("technology");
    // Read mode names the row that needs attention on the card header.
    expect((await screen.findByTestId("settings.organization.attention-software")).textContent).toBe("1 needs attention");
    fireEvent.click(screen.getByRole("button", { name: /Edit Software/ }));
    const bar = await screen.findByTestId("settings.organization.list-save-bar");
    // 25 rows a page, never the 150.
    expect(screen.getAllByTestId("settings.organization.tech-row")).toHaveLength(25);
    const save = within(bar).getByRole("button", { name: "Save" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    const first = screen.getAllByTestId("settings.organization.tech-row")[0];
    fireEvent.click(within(first).getByRole("button", { name: "Remove" }));
    expect(bar.textContent).toContain("1 removed");
    fireEvent.click(within(screen.getAllByTestId("settings.organization.tech-row")[0]).getByRole("button", { name: /Undo/ }));
    expect(bar.textContent).toContain("No change yet");
    fireEvent.click(screen.getByRole("button", { name: "Add a product" }));
    const product = await screen.findByRole("textbox", { name: "Product" });
    await waitFor(() => expect(document.activeElement).toBe(product));
    fireEvent.change(product, { target: { value: "Jira" } });
    // The vendor field suggests the vendors already in the list (slice 2): an input with a list is a combobox.
    fireEvent.change(screen.getByRole("combobox", { name: "Vendor" }), { target: { value: "Atlassian" } });
    fireEvent.keyDown(product, { key: "Enter" });
    expect(bar.textContent).toContain("1 added");
    fireEvent.click(save);
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(put).not.toHaveBeenCalled();
    const [path, body] = patch.mock.calls[0] as [string, { fields: Record<string, unknown> & { software: { product: string }[] }; revision: number }];
    expect(path).toBe("/organization");
    // The network check of #1752: the card's own list alone travels, never another field or an asset row.
    expect(Object.keys(body.fields)).toEqual(["software"]);
    expect(body.revision).toBe(CONTEXT.revision);
    expect(body.fields.software).toHaveLength(151);
    expect(body.fields.software[150].product).toBe("Jira");
  });

  it("keeps the linked assets count on a renamed row before Save, its exact value on hover (#6629)", async () => {
    const user = userEvent.setup();
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) =>
      path === "/inventory/primary-assets/link-counts" ? { items: { payments: { total: 1234, manual: 1234, opencrq: 0, rule: 0 } } } : base(path),
    );
    renderPage("business");
    expect(await screen.findByText("1.2K linked assets")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Edit Primary assets/ }));
    await screen.findByTestId("settings.organization.list-save-bar");
    fireEvent.click(within(screen.getByTestId("settings.organization.primary-asset-row")).getByText("Payments"));
    fireEvent.change(await screen.findByDisplayValue("Payments"), { target: { value: "Payments EU" } });
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    const row = await screen.findByTestId("settings.organization.primary-asset-row");
    await waitFor(() => expect(within(row).getByText("Payments EU")).toBeTruthy());
    await user.hover(within(row).getByText("1.2K linked assets"));
    expect((await screen.findByRole("tooltip")).textContent).toBe("1,234");
  });

  it("says which primary asset it renamed, so its links follow, and that none was when only another field changed (#6629)", async () => {
    patch.mockResolvedValue({ ...CONTEXT, revision: 4 });
    const saveWith = async (current: string, next: string, times: number) => {
      fireEvent.click(await screen.findByRole("button", { name: /^Edit Primary assets/ }));
      const bar = await screen.findByTestId("settings.organization.list-save-bar");
      fireEvent.click(within(screen.getByTestId("settings.organization.primary-asset-row")).getByText("Payments"));
      fireEvent.change(await screen.findByDisplayValue(current), { target: { value: next } });
      fireEvent.click(within(bar).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(patch).toHaveBeenCalledTimes(times));
      return patch.mock.calls[times - 1][1] as { fields: { primary_assets: { name: string }[] }; renamed_primary_assets: Record<string, string> };
    };
    renderPage("business");
    const renamed = await saveWith("Payments", "Payments EU", 1);
    expect(renamed.fields.primary_assets[0].name).toBe("Payments EU");
    expect(renamed.renamed_primary_assets).toEqual({ "Payments EU": "Payments" });
    const edited = await saveWith("Cards", "Card schemes", 2);
    expect(edited.renamed_primary_assets).toEqual({});
  });

  it("draws no asset or group table on the Exposure tab: the rows are on their row APIs, never on the profile (#1752 slice 3b)", async () => {
    renderPage("exposure");
    await screen.findByTestId("settings.organization.panel-exposure");
    expect(screen.queryByTestId("settings.organization.asset-groups")).toBeNull();
    expect(screen.queryByTestId("settings.organization.assets-exposure")).toBeNull();
    expect(put).not.toHaveBeenCalled();
  });

  it("drops an exposure card's edit on Cancel, nothing sent (#12256 slice 2)", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Edit Enterprise knowledge/ }));
    const card = screen.getByTestId("settings.organization.enterprise-knowledge");
    fireEvent.click(within(card).getByRole("button", { name: "Link a knowledge base" }));
    fireEvent.click(within(within(card).getByTestId("settings.save-bar")).getByRole("button", { name: "Cancel" }));
    expect(within(card).queryByTestId("settings.save-bar")).toBeNull();
    expect(put).not.toHaveBeenCalled();
    // The focus goes back to the card's Edit, never to the page body (#12271 UX r1 B3).
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: /Edit Enterprise knowledge/ })));
  });

  it("returns the focus to a list card's Edit on Cancel (#12271 UX r1 B3)", async () => {
    renderPage("business");
    fireEvent.click(await screen.findByRole("button", { name: /Edit Primary assets/ }));
    const bar = await screen.findByTestId("settings.organization.list-save-bar");
    fireEvent.click(within(bar).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: /Edit Primary assets/ })));
  });


  it("pastes a list into a card in edit, skips the rows already there, sets a vendor on the selected rows and saves (#12256 slice 2)", async () => {
    const base = get.getMockImplementation()!;
    const tech = [{ product: "Jira", vendor: "Atlassian", cpe: "" }, { product: "Slack", vendor: "", cpe: "" }];
    get.mockImplementation(async (path: string) => (path === "/organization" ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: tech } } : base(path)));
    patch.mockResolvedValue({ ...CONTEXT, revision: 4 });
    renderPage("technology");
    // Paste a list waits for the card's Edit.
    expect(screen.queryByTestId("settings.organization.paste-software")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: /Edit Software/ }));
    const bar = await screen.findByTestId("settings.organization.list-save-bar");
    fireEvent.click(screen.getByTestId("settings.organization.paste-software"));
    const dialog = await screen.findByTestId("settings.organization.paste-dialog");
    fireEvent.change(within(dialog).getByTestId("settings.organization.paste-text"), { target: { value: "jira, atlassian\nNotion; Notion Labs\n, nobody" } });
    const preview = within(dialog).getByTestId("settings.organization.paste-preview");
    expect(preview.textContent).toContain("1 row to add");
    expect(preview.textContent).toContain("1 already in the list");
    expect(preview.textContent).toContain("1 line not read");
    fireEvent.click(within(dialog).getByTestId("settings.organization.paste-add"));
    await waitFor(() => expect(screen.queryByTestId("settings.organization.paste-dialog")).toBeNull());
    expect(bar.textContent).toContain("1 added");
    // The added row takes the focus, never the page body (#12271 UX r1 B3).
    await waitFor(() => expect(document.activeElement?.tagName).toBe("TR"));
    expect(document.activeElement?.textContent).toContain("Notion");
    // Select Slack and Notion, set their vendor in one go.
    for (const name of ["Slack", "Notion"]) {
      const row = screen.getAllByTestId("settings.organization.tech-row").find((line) => line.textContent?.includes(name))!;
      fireEvent.click(within(row).getByRole("checkbox"));
    }
    const bulk = screen.getByTestId("settings.organization.bulk-set");
    fireEvent.change(within(bulk).getByRole("combobox", { name: "Value of Vendor" }), { target: { value: "Acme" } });
    fireEvent.click(within(bulk).getByTestId("settings.organization.bulk-apply"));
    expect(bar.textContent).toContain("1 added, 1 edited");
    fireEvent.click(within(bar).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const [, body] = patch.mock.calls[0] as [string, { fields: { software: { product: string; vendor: string }[] } }];
    expect(body.fields.software).toEqual([
      { product: "Jira", vendor: "Atlassian", cpe: "" },
      { product: "Slack", vendor: "Acme", cpe: "" },
      { product: "Notion", vendor: "Acme", cpe: "" },
    ]);
  });

  it("reads and pastes the version the organization runs on a software row, and saves it only when set (CTEM-11, #928)", async () => {
    const base = get.getMockImplementation()!;
    const tech = [{ product: "Jira", vendor: "Atlassian", cpe: "", version: "9.12.2" }];
    get.mockImplementation(async (path: string) => (path === "/organization" ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: tech } } : base(path)));
    patch.mockResolvedValue({ ...CONTEXT, revision: 4 });
    renderPage("technology");
    const row = (await screen.findByText("Jira")).closest("tr")!;
    expect(within(row).getByText("9.12.2")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: /Edit Software/ }));
    const bar = await screen.findByTestId("settings.organization.list-save-bar");
    fireEvent.click(screen.getByTestId("settings.organization.paste-software"));
    const dialog = await screen.findByTestId("settings.organization.paste-dialog");
    fireEvent.change(within(dialog).getByTestId("settings.organization.paste-text"), { target: { value: "nginx, F5, , 1.25.3\nSlack, Salesforce" } });
    fireEvent.click(within(dialog).getByTestId("settings.organization.paste-add"));
    await waitFor(() => expect(screen.queryByTestId("settings.organization.paste-dialog")).toBeNull());
    fireEvent.click(within(bar).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const [, body] = patch.mock.calls[0] as [string, { fields: { software: Record<string, string>[] } }];
    expect(body.fields.software).toEqual([
      { product: "Jira", vendor: "Atlassian", cpe: "", version: "9.12.2" },
      { product: "nginx", vendor: "F5", cpe: "", version: "1.25.3" },
      // No version typed: none saved, so a profile that never declares one keeps its shape.
      { product: "Slack", vendor: "Salesforce", cpe: "" },
    ]);
  });

  it("keeps a card's unsaved rows: page Edit and the field jumps wait, and Next still pages with an added row open (#12261 UX r1 B1, B3)", async () => {
    const base = get.getMockImplementation()!;
    const tech = Array.from({ length: 60 }, (_, i) => ({ product: `Product ${String(i).padStart(3, "0")}`, vendor: "Vendor", cpe: "" }));
    get.mockImplementation(async (path: string) => (path === "/organization" ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: tech } } : base(path)));
    renderPage("technology");
    fireEvent.click(await screen.findByRole("button", { name: /Edit Software/ }));
    const editor = await screen.findByTestId("settings.organization.list-editor");
    fireEvent.click(screen.getByRole("button", { name: "Add a product" }));
    const product = await screen.findByRole("textbox", { name: "Product" });
    fireEvent.change(product, { target: { value: "Jira" } });
    // B1: the card keeps its row (CTEM > Inventory draws no page-wide Edit, #1178).
    expect(screen.queryByTestId("settings.organization.edit")).toBeNull();
    expect(editor.getAttribute("data-changes")).toBe("1");
    // B3: the pager moves while the added row is open.
    fireEvent.click(within(editor).getByRole("button", { name: "Next page" }));
    await waitFor(() => expect(within(editor).getByText(/Page 2 of/)).toBeTruthy());
  });

  it("filters the rows that need attention while editing, and Esc puts an open row back (#12256)", async () => {
    const base = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) =>
      path === "/organization"
        ? { ...CONTEXT, profile: { ...CONTEXT.profile, software: [{ product: "Concord", vendor: "", cpe: "" }, { product: "Jira", vendor: "Atlassian", cpe: "" }] } }
        : base(path),
    );
    renderPage("technology");
    fireEvent.click(await screen.findByRole("button", { name: /Edit Software/ }));
    await screen.findByTestId("settings.organization.list-save-bar");
    const marks = screen.getAllByRole("img", { name: "Vendor is empty" });
    expect(marks).toHaveLength(1);
    fireEvent.click(screen.getByText("Jira"));
    const product = await screen.findByDisplayValue("Jira");
    fireEvent.change(product, { target: { value: "Jirra" } });
    fireEvent.keyDown(product, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("textbox", { name: "Product" })).toBeNull());
    expect(screen.getByText("Jira")).toBeTruthy();
    expect(screen.getByTestId("settings.organization.list-save-bar").textContent).toContain("No change yet");
  });

  it("keeps search, sort and the pager on the primary assets while editing (#12256; was: none while editing)", async () => {
    renderPage("business");
    await screen.findByText("Payments");
    // The primary assets card: its own search box in read mode, none while editing. The form's pickers
    // (ticketing, regions) render only while editing since #10855, so the count is read inside the card.
    const primaryAssetsTable = () => screen.getByTestId("settings.organization.primary-asset-row").closest("table")!;
    const searchNear = () => primaryAssetsTable().parentElement?.parentElement?.querySelectorAll("input[placeholder='Search...']").length ?? 0;
    expect(searchNear()).toBeGreaterThan(0);
    expect(primaryAssetsTable().querySelector("th[aria-sort]")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Edit Primary assets/ }));
    await screen.findByTestId("settings.organization.list-save-bar");
    expect(searchNear()).toBeGreaterThan(0);
    expect(primaryAssetsTable().querySelector("th[aria-sort]")).toBeTruthy();
    expect(screen.getAllByTestId("settings.organization.primary-asset-row")).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Remove" }).length).toBeGreaterThan(0);
  });

  it("saves the edited profile as a form version", async () => {
    put.mockResolvedValue({ ...CONTEXT, revision: 4 });
    renderPage("risk");
    await screen.findByTestId("settings.organization.panel-risk");
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.change(screen.getByLabelText("Loaded hourly rate"), { target: { value: "120" } });
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    const [path, body] = put.mock.calls[0] as [string, { profile: { loaded_hourly_rate: number; regions: string[] }; source: string; revision: number | null }];
    expect(path).toBe("/organization");
    expect(body.source).toBe("form");
    // The revision the form opened on travels: a card of the same page saved since answers 409, never overwritten (#5512 review).
    expect(body.revision).toBe(3);
    expect(body.profile.loaded_hourly_rate).toBe(120);
    // The picked regions travel as the list of codes, unchanged.
    expect(body.profile.regions).toEqual(["FR"]);
  });

  it("refuses an amount that is not a number without calling the API", async () => {
    renderPage("risk");
    await screen.findByTestId("settings.organization.panel-risk");
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.change(screen.getByLabelText("Loaded hourly rate"), { target: { value: "abc" } });
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    // The error is inline under the field and tied to it, never a toast (UX B4).
    const error = await screen.findByRole("alert");
    expect(error.textContent).toBe("Not a valid amount: type a number, without letters, 0 or more.");
    expect(screen.getByLabelText("Loaded hourly rate").getAttribute("aria-describedby")).toBe(error.id);
    expect(put).not.toHaveBeenCalled();
  });

  it("marks the refused amount invalid and focuses it, until it is edited", async () => {
    renderPage("risk");
    await screen.findByTestId("settings.organization.panel-risk");
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    const rate = screen.getByRole("textbox", { name: "Loaded hourly rate" });
    fireEvent.change(rate, { target: { value: "12O" } });
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    await waitFor(() => expect(rate).toHaveAttribute("aria-invalid", "true"));
    expect(document.activeElement).toBe(rate);
    expect(screen.getByRole("textbox", { name: "Escalation threshold" })).not.toHaveAttribute("aria-invalid", "true");
    fireEvent.change(rate, { target: { value: "120" } });
    expect(rate).not.toHaveAttribute("aria-invalid", "true");
  });

  it("draws the amount's unit inside the field's own box, hidden from assistive tech (UX round 2 B1)", async () => {
    renderPage("risk");
    await screen.findByTestId("settings.organization.panel-risk");
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    const rate = await screen.findByRole("textbox", { name: "Loaded hourly rate" });
    // The unit is a decoration beside the input, in the same positioned box: the
    // screen reader reads the field's label, never the suffix.
    const unit = screen.getByText("EUR per hour");
    expect(unit).toHaveAttribute("aria-hidden");
    expect(unit.parentElement?.contains(rate)).toBe(true);
    expect(rate.contains(unit)).toBe(false);
  });

  it("labels the currency field with its own key, not the chart number format (UX round 2 B3)", async () => {
    renderPage("risk");
    await screen.findByTestId("settings.organization.panel-risk");
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    expect(await screen.findByText("Currency of the amounts", { selector: "label" })).toBeTruthy();
  });

  it("shows no region picker at rest, and the picker tied to its help line on Edit (UX round 2 B2, #10855)", async () => {
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    await screen.findByTestId("settings.organization.identity");
    expect(screen.queryByRole("combobox", { name: "Regions of operation" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    const regions = await screen.findByRole("combobox", { name: "Regions of operation" });
    expect(regions).not.toBeDisabled();
    expect(document.getElementById(regions.getAttribute("aria-describedby") ?? "")).toBeTruthy();
  });

  // The PIR list lives on the Prioritization policy of CTEM > Inventory > Exposure policy (#1889).
  const renderPolicy = () =>
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/cases/configuration"]}>
        <OrganizationSection embed={{ cards: ["prioritization_policy"] }} />
      </MemoryRouter>,
    );
  const editPolicy = async () => fireEvent.click(await screen.findByTestId("settings.organization.edit-prioritization_policy"));

  it("draws no PIR list, PIR minimum or PIR source on the Prioritization policy: they are the Intelligence policy's (#2435)", async () => {
    renderPolicy();
    const card = await screen.findByTestId("settings.organization.prioritization-policy");
    expect(within(card).queryByText("Priority intelligence requirements (PIRs)")).toBeNull();
    expect(within(card).queryByText(/PIR score minimum/)).toBeNull();
    expect(within(card).queryByTestId("organization-sources")).toBeNull();
    await editPolicy();
    expect(within(card).queryByRole("combobox", { name: "Priority intelligence requirements (PIRs)" })).toBeNull();
    expect(within(card).queryByText(/PIR score minimum/)).toBeNull();
  });

  it("has no OpenCRQ button on the primary assets card: the OpenCRQ source is run from Inventory > Configuration (#1754)", async () => {
    renderPage("business");
    await screen.findByTestId("settings.organization.primary-assets");
    expect(screen.queryByRole("button", { name: /Check against OpenCRQ/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Sync with OpenCRQ now/ })).toBeNull();
    expect(screen.queryByTestId("settings.organization.primary-assets-source")).toBeNull();
    expect(post).not.toHaveBeenCalledWith("/inventory/opencrq-sync", expect.anything());
  });

  it("names no source on the primary assets card, even with an OpenCRQ primary-asset sync saved (#1883)", async () => {
    const opencrqSync = { id: "s-crq", section: "primary_assets", source: "opencrq", filters: {}, batch_type: "", remove_gone: false, frequency: "daily", hour: 6, minute: 0, weekday: 0, timezone: "UTC", enabled: true, paused_reason: "", owner_email: "admin@example.com", next_run_at: null, last_run_at: new Date().toISOString(), last_result: { added: 1, updated: 0, removed: 0, version: 4, error: null } };
    const base = get.getMockImplementation();
    get.mockImplementation(async (path: string) => (path.startsWith("/inventory/syncs") ? [opencrqSync] : base?.(path)));
    renderPage("business");
    const card = await screen.findByTestId("settings.organization.primary-assets");
    expect(screen.queryByTestId("settings.organization.primary-assets-source")).toBeNull();
    expect(card.textContent).not.toMatch(/Synced from OpenCRQ|not run yet|OpenCRQ sync/);
    expect(get).not.toHaveBeenCalledWith(expect.stringMatching(/^\/inventory\/syncs\?.*scope=inventory/));
  });

  it("never mounts the PIR sources for a reader of the Prioritization policy: no administrators-only syncs or sources read (#1938)", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/cases/configuration"]}>
        <OrganizationSection embed={{ cards: ["prioritization_policy"], readOnly: true }} />
      </MemoryRouter>,
    );
    const card = await screen.findByTestId("settings.organization.prioritization-policy");
    expect(within(card).queryByTestId("organization-sources")).toBeNull();
    expect(get).not.toHaveBeenCalledWith(expect.stringMatching(/^\/inventory\/(syncs|sources)/));
  });

  it("reads a former Knowledge and sources link as the Organization tab, which holds its cards, with no Sources and syncs (#1975, #1938)", async () => {
    renderPage("knowledge");
    const panel = await screen.findByTestId("settings.organization.panel-organization");
    expect(within(panel).getByTestId("settings.organization.enterprise-knowledge")).toBeTruthy();
    expect(within(panel).queryByTestId("organization-sources")).toBeNull();
    expect(screen.queryByTestId("settings.organization.knowledge-header")).toBeNull();
    expect(screen.queryAllByRole("tab")).toHaveLength(0);
  });

  it("opens ?setup on the Organization profile with the save bar; a risk field is set on CTEM > Cases (#1975, #5131)", async () => {
    // The Organization tab mounts the enterprise knowledge card: every list read answers a list.
    get.mockImplementation(async (path: string) =>
      path === "/organization" ? { ...CONTEXT, missing_fields: ["risk_appetite.approval_threshold"] } : [],
    );
    renderWithProviders(
      <MemoryRouter initialEntries={["/settings/organization?setup=1"]}>
        <OrganizationSection />
        <LocationProbe />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId("settings.organization.panel-organization")).toBeTruthy();
    expect(screen.queryByTestId("settings.organization.panel-risk")).toBeNull();
    expect(screen.getByRole("button", { name: /^Save/ })).toBeTruthy();
  });

  it("names an OpenCRQ primary asset in the Source column, with no OpenCRQ column or icon of its own (#5263)", async () => {
    get.mockImplementation(async (path: string) =>
      path === "/organizations" || path === "/integrations"
        ? []
        : {
            ...CONTEXT,
            profile: { ...CONTEXT.profile, primary_assets: [{ ...CONTEXT.profile.primary_assets[0], source: "opencrq", external_id: "a-1" }] },
          },
    );
    renderPage("business");
    const row = await screen.findByTestId("settings.organization.primary-asset-row");
    expect(within(row.closest("table")!).queryByRole("columnheader", { name: /^OpenCRQ/ })).toBeNull();
    expect(screen.queryByRole("img", { name: "Linked to OpenCRQ" })).toBeNull();
    expect(within(row).getByText("OpenCRQ")).toBeTruthy();
  });

  it("names every source of a merged primary asset in its Source column, as on Assets (#5263)", async () => {
    get.mockImplementation(async (path: string) =>
      path === "/organizations" || path === "/integrations"
        ? []
        : {
            ...CONTEXT,
            profile: { ...CONTEXT.profile, primary_assets: [{ ...CONTEXT.profile.primary_assets[0], source: "manual", sources: ["manual", "opencrq"] }] },
          },
    );
    renderPage("business");
    const row = await screen.findByTestId("settings.organization.primary-asset-row");
    expect(within(row).getByText("Entered by hand, OpenCRQ")).toBeTruthy();
  });

  it("opens a primary asset from a click anywhere on its row, a Not set cell included (Sam, 13 Dec 2026)", async () => {
    renderPage("business");
    const row = await screen.findByTestId("settings.organization.primary-asset-row");
    const blank = within(row).queryAllByText("Not set")[0] ?? within(row).getByText(/^Critical/);
    fireEvent.click(blank);
    expect(screen.getByTestId("location-probe").textContent).toMatch(/^\/ctem\/inventory\/primary-assets\/[^/?]+$/);
  });

  it("filters the primary assets like the assets: Criticality, Source, Business service, Owner and Linked assets (#5263)", async () => {
    renderPage("business");
    const card = await screen.findByTestId("settings.organization.primary-assets");
    await within(card).findByTestId("settings.organization.primary-asset-row");
    for (const label of ["Criticality", "Source", "Business service", "Owner", "Linked assets"]) {
      // The filter pill opens a menu (aria-expanded); a column header of the same name only sorts.
      expect(within(card).getAllByRole("button", { name: label }).some((button) => button.hasAttribute("aria-expanded"))).toBe(true);
    }
  });

  it("opens in edit mode with the save bar when ?setup=1 asks for it, nothing saved before Save (#5187)", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/settings/organization?setup=1"]}>
        <OrganizationSection />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("button", { name: /Save/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByTestId("settings.organization.setup-guide")).toBeNull();
    expect(post).not.toHaveBeenCalled();
    expect(put).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.getByRole("button", { name: /^Edit$/ })).toBeTruthy());
  });

  it("a link to one card (?card=) focuses the card on CTEM > Inventory > Business (CTEM calls to action, #1690)", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/inventory/business?card=primary_assets"]}>
        <OrganizationSection embed={{ cards: INVENTORY_CARDS.business }} />
      </MemoryRouter>,
    );
    await waitFor(() => expect((document.activeElement as HTMLElement | null)?.id ?? "").toMatch(/-primary_assets$/));
  });

  it("lands ?card=tracked_organizations on the card root, never on a wrapper (UX r1 B2 on #108)", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/inventory/business?card=tracked_organizations"]}>
        <OrganizationSection embed={{ cards: INVENTORY_CARDS.business }} />
      </MemoryRouter>,
    );
    await waitFor(() => expect((document.activeElement as HTMLElement | null)?.id ?? "").toMatch(/-tracked_organizations$/));
    // The focused element is the card itself, so the focus ring keeps the card's radius.
    expect(document.activeElement?.getAttribute("data-testid")).toBe("settings.organizations");
    expect(document.activeElement?.getAttribute("data-anchor")).toBe("card");
  });

  it("lands ?card=outside_lens on the outside lens card root (UX r1 B1 on #1159)", async () => {
    // The card lives on CTEM > Inventory (#1178), which mounts the Exposure cards.
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/inventory?card=outside_lens"]}>
        <OrganizationSection embed={{ cards: INVENTORY_CARDS.exposure }} />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId("settings.organization.panel-exposure")).toBeTruthy();
    await waitFor(() => expect((document.activeElement as HTMLElement | null)?.id ?? "").toMatch(/-outside_lens$/));
    expect(document.activeElement?.getAttribute("data-testid")).toBe("settings.organization.outside-lens");
    expect(document.activeElement?.getAttribute("data-anchor")).toBe("card");
    // Like its siblings it never folds on CTEM > Inventory (#1690).
    const card = screen.getByTestId("settings.organization.outside-lens");
    expect(within(card).queryAllByRole("button").some((button) => button.hasAttribute("aria-expanded"))).toBe(false);
  });

  it("draws Edit as the one header action: no Draft, no version line, no onboarding (#5187)", async () => {
    renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
    await screen.findByTestId("settings.organization.identity");
    expect(screen.getByTestId("settings.organization.edit")).toBeTruthy();
    expect(screen.queryByTestId("settings.organization.draft-open")).toBeNull();
    expect(screen.queryByText(/^Version \d+, saved/)).toBeNull();
    expect(screen.queryByTestId("settings.organization.continue-onboarding")).toBeNull();
    expect(screen.queryByRole("button", { name: /Restore from a past version/ })).toBeNull();
  });

  describe("the profile form", () => {
    it("hides the summary cards in edit mode so the form starts at the top", async () => {
      renderWithProviders(<MemoryRouter><OrganizationSection /></MemoryRouter>);
      expect(await screen.findByTestId("settings.organization.overview")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
      await waitFor(() => expect(screen.queryByTestId("settings.organization.overview")).toBeNull());
    });
  });
});
