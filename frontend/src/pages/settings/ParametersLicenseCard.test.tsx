// Settings > Platform, the Enterprise License card: what it shows per licence
// state, in XTM One and in Copilot mode, and what its install and remove flow
// does. The card stays as it is whatever the Filigran Experience page shows
// (#3595), so these cases pin its behaviour and copy.
// Asserted on roles and text (src/no-class-name-assertions.test.ts).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import type { XTMLicense } from "@/hooks/usePlatformConfig";
import { renderWithProviders } from "@/testing/providers";

const { get, put } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), api: { get, put, post: vi.fn(), delete: vi.fn() } }));

const state = vi.hoisted(() => ({
  xtmOne: true,
  edition: "community" as "enterprise" | "community" | "",
  license: null as unknown,
  source: "none",
  licensed: false,
  quotas: { daily: 10, monthly: 100, yearly: 1000 },
}));

// The licence answers the card reads; every other hook of the module stays the real one.
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useIsXtmOne: () => state.xtmOne,
  useEdition: () => state.edition,
  useXTMLicense: () => state.license,
  useAgenticAIEnabled: () => state.licensed,
  useAgenticSource: () => state.source,
  usePlatformConfig: () => ({ agentic_quotas: state.quotas }),
}));

import { ParametersSection } from "./ParametersSection";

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
    agentic_quotas: { daily: 50, monthly: null, yearly: null },
    license_source: "database",
    sub_licenses: { opencti_ids: ["global"], openaev_ids: [], opencrq_ids: [] },
    ...overrides,
  };
}

function setLicensed(overrides: Partial<XTMLicense> = {}) {
  state.edition = "enterprise";
  state.licensed = true;
  state.license = license(overrides);
  state.source = "xtm_license";
}

function mockSettings(settings: { has_db_license?: boolean; has_env_license?: boolean }) {
  get.mockImplementation((path: string) => (path === "/settings/platform" ? Promise.resolve(settings) : new Promise(() => {})));
}

/** The section, once the settings have loaded and it draws its cards instead of the spinner. */
async function renderSection() {
  const view = renderWithProviders(<MemoryRouter><ParametersSection /></MemoryRouter>);
  await waitFor(() => expect(screen.queryByText("Loading...")).not.toBeInTheDocument());
  return view;
}

/** The "License certificate (PEM)" field and the submit button of the open install form. */
async function openInstall(user: ReturnType<typeof userEvent.setup>, buttonName: string) {
  await user.click(screen.getByRole("button", { name: buttonName }));
  const field = await screen.findByLabelText(/License certificate \(PEM\)/);
  const submit = () => screen.getAllByRole("button", { name: buttonName }).slice(-1)[0];
  return { field, submit };
}

beforeEach(() => {
  cleanup();
  get.mockReset();
  put.mockReset().mockResolvedValue({});
  state.xtmOne = true;
  state.edition = "community";
  state.license = null;
  state.source = "none";
  state.licensed = false;
  state.quotas = { daily: 10, monthly: 100, yearly: 1000 };
  mockSettings({});
});

describe("Settings > Platform Enterprise License card, XTM One", () => {
  it("shows a database license with its details and the Update and Remove actions", async () => {
    setLicensed();
    mockSettings({ has_db_license: true });
    await renderSection();
    expect(screen.getByText("Enterprise License")).toBeInTheDocument();
    expect(screen.getByText("Acme Corp")).toBeInTheDocument();
    expect(screen.getByText("standard")).toBeInTheDocument();
    expect(screen.getByText(/2027/)).toBeInTheDocument();
    expect(screen.getByText("Database")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove License" })).toBeInTheDocument();
  });

  it("offers no Remove for a license that is not stored in the database", async () => {
    setLicensed();
    mockSettings({ has_db_license: false });
    await renderSection();
    expect(screen.getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove License" })).not.toBeInTheDocument();
  });

  it("shows an environment license with the override note and no install, update or remove action", async () => {
    setLicensed({ license_source: "env_var" });
    mockSettings({ has_env_license: true });
    await renderSection();
    expect(screen.getByText("Environment variable override active")).toBeInTheDocument();
    expect(screen.getByText("Environment variable")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Update License" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove License" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Install License" })).not.toBeInTheDocument();
  });

  it("explains Community Edition and offers Install License, Start free trial and Contact Filigran", async () => {
    await renderSection();
    expect(screen.getByText("Community Edition: AI is not activated on this deployment.")).toBeInTheDocument();
    expect(screen.getByText(/Everything is already installed\./)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start free trial" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Contact Filigran" })).toBeInTheDocument();
  });

  it("tells an environment license that failed validation, with no license active", async () => {
    mockSettings({ has_env_license: true });
    await renderSection();
    expect(screen.getByText(/environment variable is set but the license failed validation/)).toBeInTheDocument();
  });

  it("shows the included allowance, and no free trial, for an Enterprise Edition inherited from a connected platform", async () => {
    state.edition = "enterprise";
    state.licensed = true;
    state.source = "ee_platform";
    await renderSection();
    expect(screen.getByText(/Enterprise Edition is active through your connected Enterprise Edition platform/)).toBeInTheDocument();
    expect(screen.getByText(/10 per day, 100 per month, 1000 per year/)).toBeInTheDocument();
    expect(screen.getByText("Install a Filigran license to carry your own agentic capacity, sized to your usage.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start free trial" })).not.toBeInTheDocument();
  });
});

describe("Settings > Platform Enterprise License card, Copilot mode", () => {
  beforeEach(() => {
    state.xtmOne = false;
    state.edition = "";
  });

  it("asks for a license and says Not Activated, never an edition", async () => {
    await renderSection();
    expect(screen.getByText("No license detected. Install a Filigran license to use this platform.")).toBeInTheDocument();
    expect(screen.getByText("Not Activated")).toBeInTheDocument();
    expect(screen.queryByText(/Community Edition/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start free trial" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
  });

  it("shows an active license as Active, and a trial as Trial", async () => {
    state.licensed = true;
    state.license = license();
    mockSettings({ has_db_license: true });
    const { unmount } = await renderSection();
    expect(screen.getByText("Active")).toBeInTheDocument();
    expect(screen.queryByText(/Enterprise Edition/)).not.toBeInTheDocument();
    unmount();

    state.license = license({ license_type: "trial" });
    await renderSection();
    expect(screen.getByText("Trial")).toBeInTheDocument();
  });
});

describe("Settings > Platform Enterprise License card, install and remove", () => {
  it("refuses an empty certificate inline, sends nothing and keeps the form open", async () => {
    const user = userEvent.setup();
    await renderSection();
    const { submit } = await openInstall(user, "Install License");
    await user.click(submit());
    expect(await screen.findByText("Paste the license certificate.")).toBeInTheDocument();
    expect(put).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/License certificate \(PEM\)/)).toBeInTheDocument();
  });

  it("shows the backend's message inline for an invalid certificate and never reports success", async () => {
    put.mockRejectedValue(new Error("The license certificate is not valid for this platform."));
    const user = userEvent.setup();
    await renderSection();
    const { field, submit } = await openInstall(user, "Install License");
    await user.type(field, "-----BEGIN CERTIFICATE-----");
    await user.click(submit());
    expect(await screen.findByText("The license certificate is not valid for this platform.")).toBeInTheDocument();
    expect(put).toHaveBeenCalledWith("/settings/platform", { enterprise_license: "-----BEGIN CERTIFICATE-----" });
    expect(screen.getByLabelText(/License certificate \(PEM\)/)).toBeInTheDocument();
  });

  it("closes the form and refreshes the platform data once the certificate is saved", async () => {
    const user = userEvent.setup();
    const { client } = await renderSection();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { field, submit } = await openInstall(user, "Install License");
    await user.type(field, "-----BEGIN CERTIFICATE-----");
    await user.click(submit());
    await waitFor(() => expect(screen.queryByLabelText(/License certificate \(PEM\)/)).not.toBeInTheDocument());
    expect(put).toHaveBeenCalledTimes(1);
    const keys = invalidate.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey));
    expect(keys).toContain(JSON.stringify(["platform-settings"]));
    expect(keys).toContain(JSON.stringify(["platform-config"]));
  });

  it("titles the form Update for an existing license and warns when an environment license takes priority", async () => {
    setLicensed();
    mockSettings({ has_db_license: true, has_env_license: true });
    const user = userEvent.setup();
    await renderSection();
    await openInstall(user, "Update License");
    expect(screen.getByText("Update Enterprise License")).toBeInTheDocument();
    expect(screen.getByText(/environment variable is set and will take priority/)).toBeInTheDocument();
  });

  it("cancels the form without sending anything", async () => {
    const user = userEvent.setup();
    await renderSection();
    await openInstall(user, "Install License");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByLabelText(/License certificate \(PEM\)/)).not.toBeInTheDocument());
    expect(put).not.toHaveBeenCalled();
  });

  it("asks for a confirmation before it removes the license, and sends nothing when it is declined", async () => {
    setLicensed();
    mockSettings({ has_db_license: true });
    const user = userEvent.setup();
    await renderSection();
    await user.click(screen.getByRole("button", { name: "Remove License" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Remove Enterprise License")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(put).not.toHaveBeenCalled();
  });

  it("removes the license once confirmed", async () => {
    setLicensed();
    mockSettings({ has_db_license: true });
    const user = userEvent.setup();
    await renderSection();
    await user.click(screen.getByRole("button", { name: "Remove License" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Remove License" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/settings/platform", { enterprise_license: "" }));
  });
});
