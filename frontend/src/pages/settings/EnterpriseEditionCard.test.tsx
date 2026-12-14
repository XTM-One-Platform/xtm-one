// The Enterprise Edition card of Filigran Experience (#3595): what it says per
// state of the platform, the next step it offers, and the install and remove
// flow it shares with Settings > Platform. A design-system warning raised while
// it renders fails these tests (vitest.setup.ts).
// Asserted on roles and text (src/no-class-name-assertions.test.ts).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import type { XTMLicense } from "@/hooks/usePlatformConfig";
import { renderWithProviders, testQueryClient } from "@/testing/providers";

const { get, put } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), api: { get, put, post: vi.fn(), delete: vi.fn() } }));

const state = vi.hoisted(() => ({
  edition: "community" as "enterprise" | "community" | "",
  license: null as unknown,
  source: "none",
  quotas: { daily: 10, monthly: 100, yearly: 1000 },
}));

vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useEdition: () => state.edition,
  useXTMLicense: () => state.license,
  useAgenticSource: () => state.source,
  usePlatformConfig: () => ({ agentic_quotas: state.quotas }),
}));

import { EnterpriseEditionCard } from "./EnterpriseEditionCard";

function license(overrides: Partial<XTMLicense> = {}): XTMLicense {
  return {
    valid: true,
    customer: "Acme Corp",
    license_type: "standard",
    start: "2026-06-15T00:00:00Z",
    license_global: true,
    expiration: "2027-06-15T00:00:00Z",
    expired: false,
    expiration_prevention: false,
    extra_expiration: false,
    extra_expiration_days: 0,
    agentic_quotas: { daily: null, monthly: null, yearly: null },
    license_source: "database",
    sub_licenses: { opencti_ids: [], openaev_ids: [], opencrq_ids: [] },
    ...overrides,
  };
}

function setEnterprise(overrides: Partial<XTMLicense> = {}) {
  state.edition = "enterprise";
  state.license = license(overrides);
  state.source = "xtm_license";
}

function registration(overrides: Record<string, unknown> = {}) {
  return {
    id: "r1",
    platform_identifier: "opencti",
    platform_title: "OpenCTI Prod",
    platform_version: "7.4.2",
    contract: "CE",
    healthy: true,
    status: "active",
    ...overrides,
  };
}

type StoredLicenseFacts = { has_db_license?: boolean; has_env_license?: boolean };

/** The settings the last mockSettings serves, seeded into the card's cache by renderCard. */
let servedSettings: StoredLicenseFacts = {};

function mockSettings(settings: StoredLicenseFacts, registrations: unknown[] = []) {
  servedSettings = settings;
  get.mockImplementation((path: string) => {
    if (path === "/settings/platform") return Promise.resolve(settings);
    if (path === "/platform/registrations") return Promise.resolve(registrations);
    return new Promise(() => {});
  });
}

/**
 * The card with the settings already answered (the stored-license facts decide its
 * status and actions). The settings are seeded into the query cache before the first
 * render, so no assertion depends on when the /settings/platform answer reaches the
 * card under a loaded runner (a merge group run saw the Community badge for an
 * environment license, xtm-one merge_group run 48847435795).
 */
async function renderCard(options: { locale?: string } = {}) {
  const client = testQueryClient();
  client.setQueryData(["platform-settings"], servedSettings);
  const view = renderWithProviders(<EnterpriseEditionCard />, { client, locale: options.locale });
  await waitFor(() => expect(get).toHaveBeenCalledWith("/settings/platform"));
  await act(async () => {});
  return view;
}

beforeEach(() => {
  get.mockReset();
  put.mockReset().mockResolvedValue({});
  state.edition = "community";
  state.license = null;
  state.source = "none";
  state.quotas = { daily: 10, monthly: 100, yearly: 1000 };
  mockSettings({});
});

describe("EnterpriseEditionCard, Community Edition", () => {
  it("is a region named by its title, with the status said in words", async () => {
    await renderCard();
    const region = screen.getByRole("region", { name: "Enterprise Edition" });
    expect(within(region).getByRole("heading", { level: 2, name: "Enterprise Edition" })).toBeInTheDocument();
    expect(within(region).getByText("Filigran Experience")).toBeInTheDocument();
    expect(within(region).getByText("Community Edition")).toBeInTheDocument();
  });

  it("explains what Enterprise Edition unlocks and how to get it, with Install License and the free trial", async () => {
    await renderCard();
    expect(screen.getByText("Unlock agents, automations and more with Enterprise Edition")).toBeInTheDocument();
    expect(screen.getByText(/Everything is already installed\./)).toBeInTheDocument();
    for (const tile of ["Agents and chat", "Assignments and automations", "Knowledge bases", "Single sign-on, SCIM and login history"]) {
      expect(screen.getByText(tile)).toBeInTheDocument();
    }
    expect(screen.getByRole("link", { name: /Contact Filigran/ })).toHaveAttribute("href", "https://filigran.io/contact/");
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start free trial" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove License" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Contact sales" })).not.toBeInTheDocument();
  });

  it("flags a stored license that is not in force, and still offers to install one", async () => {
    state.license = license({ valid: false });
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByText("Not active")).toBeInTheDocument();
    expect(screen.getByText("The license of this platform is not active")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
  });

  it("flags an environment license that failed validation", async () => {
    mockSettings({ has_env_license: true });
    await renderCard();
    expect(screen.getByText("Not active")).toBeInTheDocument();
    expect(screen.getByText(/environment variable is set but the license failed validation/)).toBeInTheDocument();
  });
});

describe("EnterpriseEditionCard, Enterprise Edition", () => {
  it("shows an active license: source, organization, scope, start, expiration, type, and Update and Remove", async () => {
    setEnterprise();
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByText("Activated")).toBeInTheDocument();
    expect(screen.queryByText("Community Edition")).not.toBeInTheDocument();
    expect(screen.getByText("Database")).toBeInTheDocument();
    expect(screen.getByText("Acme Corp")).toBeInTheDocument();
    expect(screen.getByText("Scope")).toBeInTheDocument();
    expect(screen.getByText("Global")).toBeInTheDocument();
    expect(screen.getByText("Start date")).toBeInTheDocument();
    expect(screen.getByText(/2026/)).toBeInTheDocument();
    expect(screen.getByText("Expires")).toBeInTheDocument();
    expect(screen.getByText(/2027/)).toBeInTheDocument();
    expect(screen.getByText("standard")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove License" })).toBeInTheDocument();
  });

  it("never invents a row the platform does not serve", async () => {
    setEnterprise({ customer: null, license_type: null, start: null, expiration: null });
    await renderCard();
    expect(screen.getByText("Source")).toBeInTheDocument();
    expect(screen.queryByText("Start date")).not.toBeInTheDocument();
    expect(screen.queryByText("Organization")).not.toBeInTheDocument();
    expect(screen.queryByText("Type")).not.toBeInTheDocument();
    expect(screen.queryByText("Expires")).not.toBeInTheDocument();
  });

  it("writes the dates in the language of the app, with the time", async () => {
    setEnterprise({ start: "2026-06-15T00:00:00Z", expiration: "2027-06-15T13:45:30Z" });
    await renderCard({ locale: "fr" });
    expect(screen.getByText(/^15 juin 2026 à \d{2}:\d{2}:\d{2}$/)).toBeInTheDocument();
    expect(screen.getByText(/^15 juin 2027 à \d{2}:\d{2}:\d{2}$/)).toBeInTheDocument();
  });

  it("says a license bound to this instance is for the current instance", async () => {
    setEnterprise({ license_global: false });
    await renderCard();
    expect(screen.getByText("Current instance")).toBeInTheDocument();
    expect(screen.queryByText("Global")).not.toBeInTheDocument();
  });

  it("lists the connected platforms by name, without their version, without XTM Hub and without an unregistered one", async () => {
    setEnterprise();
    mockSettings({}, [
      registration(),
      registration({ id: "r2", platform_identifier: "openaev", platform_title: "OpenAEV Lab", platform_version: "2.9.0", healthy: false }),
      registration({ id: "r3", platform_identifier: "xtm_hub", platform_title: "XTM Hub" }),
      registration({ id: "r4", platform_title: "OpenCTI Gone", status: "unregistered", healthy: false }),
    ]);
    await renderCard();
    expect(await screen.findByText("Connected platforms")).toBeInTheDocument();
    expect(screen.getByText("OpenCTI Prod")).toBeInTheDocument();
    expect(screen.getByText("OpenAEV Lab")).toBeInTheDocument();
    expect(screen.queryByText("OpenCTI Gone")).not.toBeInTheDocument();
    expect(screen.queryByText("XTM Hub")).not.toBeInTheDocument();
    expect(screen.queryByText(/7\.4\.2|2\.9\.0/)).not.toBeInTheDocument();
    // No edition mark on a platform: the row says what is connected, nothing else.
    const row = screen.getByText("Connected platforms").parentElement as HTMLElement;
    expect(within(row).queryByText("EE")).not.toBeInTheDocument();
  });

  it("shows no connected platforms row while none is registered", async () => {
    setEnterprise();
    await renderCard();
    expect(screen.queryByText("Connected platforms")).not.toBeInTheDocument();
  });

  it("shows the connected platforms where Enterprise Edition comes from one", async () => {
    state.edition = "enterprise";
    state.license = { ...license(), valid: false };
    state.source = "ee_platform";
    mockSettings({}, [registration({ contract: "EE" })]);
    await renderCard();
    expect(await screen.findByText("OpenCTI Prod")).toBeInTheDocument();
  });

  it("offers no Remove for a license that is not stored in the database", async () => {
    setEnterprise();
    mockSettings({ has_db_license: false });
    await renderCard();
    expect(screen.getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove License" })).not.toBeInTheDocument();
  });

  it("shows an environment license as such, with the override note and no action", async () => {
    setEnterprise({ license_source: "env_var" });
    mockSettings({ has_env_license: true });
    await renderCard();
    expect(screen.getByText("Environment variable")).toBeInTheDocument();
    expect(screen.getByText("Environment variable override active")).toBeInTheDocument();
    for (const name of ["Install License", "Update License", "Remove License"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("flags a license that expires within three months, with the next step", async () => {
    setEnterprise({ expiration_prevention: true });
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByText("Expiring soon")).toBeInTheDocument();
    expect(screen.getByText("License expires within 3 months")).toBeInTheDocument();
    expect(screen.getByText(/Renew your license with Filigran before it expires/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Contact Filigran/ })).toBeInTheDocument();
  });

  it("flags a license in its grace period with the days left", async () => {
    setEnterprise({ expired: true, extra_expiration: true, extra_expiration_days: 12 });
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByText("Grace period")).toBeInTheDocument();
    expect(screen.getByText("This license has expired. Enterprise Edition stays active for 12 more days.")).toBeInTheDocument();
    expect(screen.getByText(/before the grace period ends/)).toBeInTheDocument();
  });

  it("flags a license that has expired beyond its grace period as not active", async () => {
    setEnterprise({ expired: true, extra_expiration: false });
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByText("Not active")).toBeInTheDocument();
    expect(screen.getByText("The license of this platform is not active")).toBeInTheDocument();
  });

  it("shows a connected Enterprise Edition platform as Enterprise Edition, never Community, and invites a license", async () => {
    state.edition = "enterprise";
    state.license = null;
    state.source = "ee_platform";
    await renderCard();
    expect(screen.getByText("Activated")).toBeInTheDocument();
    expect(screen.queryByText("Community Edition")).not.toBeInTheDocument();
    expect(screen.getByText("Connected Enterprise Edition platform")).toBeInTheDocument();
    expect(screen.getByText(/10 per day, 100 per month, 1000 per year/)).toBeInTheDocument();
    expect(screen.getByText("Install a Filigran license to carry your own agentic capacity, sized to your usage.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start free trial" })).not.toBeInTheDocument();
  });
});

describe("EnterpriseEditionCard, a stored license that is refused", () => {
  it("on a connected Enterprise Edition platform: stays Enterprise Edition, says the stored license is not active and what to do", async () => {
    state.edition = "enterprise";
    state.license = license({ valid: false });
    state.source = "ee_platform";
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByText("Activated")).toBeInTheDocument();
    expect(screen.getByText("The stored license is not active")).toBeInTheDocument();
    expect(screen.getByText(/Enterprise Edition stays on through your connected platform\. Install a valid license/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
  });

  it("does not raise that alert when no license is stored", async () => {
    state.edition = "enterprise";
    state.license = null;
    state.source = "ee_platform";
    await renderCard();
    expect(screen.queryByText("The stored license is not active")).not.toBeInTheDocument();
  });

  it("offers Install, not Update, and the form reads Install, when Enterprise Edition has no valid license in force", async () => {
    state.edition = "enterprise";
    state.license = license({ valid: false });
    state.source = "none";
    mockSettings({ has_db_license: true });
    const user = userEvent.setup();
    await renderCard();
    expect(screen.queryByRole("button", { name: "Update License" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Install License" }));
    expect(await screen.findByRole("dialog", { name: "Install Enterprise License" })).toBeInTheDocument();
  });

  it("offers Update when a license is in force", async () => {
    setEnterprise();
    mockSettings({ has_db_license: true });
    await renderCard();
    expect(screen.getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Install License" })).not.toBeInTheDocument();
  });
});

describe("EnterpriseEditionCard, Copilot mode", () => {
  it("renders nothing: editions are an XTM One concept", async () => {
    state.edition = "";
    renderWithProviders(<EnterpriseEditionCard />);
    expect(screen.queryByRole("region", { name: "Enterprise Edition" })).not.toBeInTheDocument();
    expect(screen.queryByText("Enterprise Edition")).not.toBeInTheDocument();
  });
});

describe("EnterpriseEditionCard, install and remove", () => {
  async function openInstall(user: ReturnType<typeof userEvent.setup>, buttonName: string) {
    await user.click(screen.getByRole("button", { name: buttonName }));
    const dialog = await screen.findByRole("dialog");
    return { dialog, field: within(dialog).getByLabelText(/License certificate \(PEM\)/) };
  }

  it("sends the certificate, refreshes the platform data and closes the form", async () => {
    const user = userEvent.setup();
    const { client } = await renderCard();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { dialog, field } = await openInstall(user, "Install License");
    await user.type(field, "-----BEGIN CERTIFICATE-----");
    await user.click(within(dialog).getByRole("button", { name: "Install License" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(put).toHaveBeenCalledWith("/settings/platform", { enterprise_license: "-----BEGIN CERTIFICATE-----" });
    const keys = invalidate.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey));
    expect(keys).toContain(JSON.stringify(["platform-settings"]));
    expect(keys).toContain(JSON.stringify(["platform-config"]));
  });

  it("titles the form Update for an existing license", async () => {
    setEnterprise();
    mockSettings({ has_db_license: true });
    const user = userEvent.setup();
    await renderCard();
    await openInstall(user, "Update License");
    expect(screen.getByRole("dialog", { name: "Update Enterprise License" })).toBeInTheDocument();
  });

  it("shows the backend's actionable message for an invalid license, keeps the form open and reports no success", async () => {
    put.mockRejectedValue(new Error("The license has expired."));
    const user = userEvent.setup();
    const { client } = await renderCard();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { dialog, field } = await openInstall(user, "Install License");
    await user.type(field, "-----BEGIN CERTIFICATE-----");
    await user.click(within(dialog).getByRole("button", { name: "Install License" }));
    expect(await within(dialog).findByText("The license has expired.")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("asks for a confirmation before it removes the license", async () => {
    setEnterprise();
    mockSettings({ has_db_license: true });
    const user = userEvent.setup();
    await renderCard();
    await user.click(screen.getByRole("button", { name: "Remove License" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove Enterprise License" });
    expect(put).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Remove License" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/settings/platform", { enterprise_license: "" }));
  });
});

describe("EnterpriseEditionCard, translations", () => {
  it("is translated in French, Spanish and Japanese", async () => {
    for (const [locale, title, status, install] of [
      ["fr", "Édition Enterprise", "Community Edition", "Installer la licence"],
      ["es", "Enterprise Edition", "Community Edition", "Instalar licencia"],
      ["ja", "Enterprise Edition", "コミュニティエディション", "ライセンスをインストール"],
    ]) {
      const { unmount } = await renderCard({ locale });
      expect(screen.getByRole("heading", { level: 2, name: title })).toBeInTheDocument();
      expect(screen.getByText(status)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: install })).toBeInTheDocument();
      unmount();
    }
  });

  it("translates the tiles and the states", async () => {
    setEnterprise({ expired: true, extra_expiration: true, extra_expiration_days: 3 });
    mockSettings({ has_db_license: true });
    const { unmount } = await renderCard({ locale: "fr" });
    expect(screen.getByText("Délai de grâce")).toBeInTheDocument();
    expect(screen.getByText(/Cette licence a expiré\./)).toBeInTheDocument();
    unmount();

    state.edition = "community";
    state.license = null;
    mockSettings({});
    await renderCard({ locale: "es" });
    expect(screen.getByText("Agentes y chat")).toBeInTheDocument();
    expect(screen.getByText("Inicio de sesión único, SCIM e historial de inicios de sesión")).toBeInTheDocument();
  });
});
