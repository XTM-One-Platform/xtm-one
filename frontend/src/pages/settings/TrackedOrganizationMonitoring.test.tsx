// The monitoring of the tracked organizations (#7464): the switch and its real state, the volume, the linked primary
// assets and the bulk change.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import type { MonitoringDetail, MonitoringStatus, Organization } from "@/hooks/api/useOrganizationsApi";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";

import { TrackedOrganizations } from "./TrackedOrganizations";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const put = vi.mocked(api.put);
const patch = vi.mocked(api.patch);

const VAULT: Organization = {
  id: "t1",
  name: "Vault Co",
  role: "tracked",
  relationship: "provider",
  criticality: "critical",
  opencti_organization_id: "identity--1",
  monitoring: "off",
  created_at: "2026-11-06T10:00:00Z",
  archived_at: null,
};
const MAIL: Organization = { ...VAULT, id: "t2", name: "Mail Co", opencti_organization_id: null };

const OFF: MonitoringStatus = {
  organization_id: "t1",
  monitoring: "off",
  state: "off",
  reason_code: null,
  reason_params: {},
  fix_route: null,
  checked_at: null,
  blocked_by: null,
  blocked_fix_route: null,
};
const CONNECTED: MonitoringStatus = { ...OFF, monitoring: "on", state: "connected", checked_at: "2026-12-31T09:00:00Z" };
const REFUSED: MonitoringStatus = { ...OFF, monitoring: "on", state: "error", reason_code: "provider_error", reason_params: { detail: "Forbidden by OpenCTI" }, fix_route: "/integrations" };

let organizations: Organization[] = [];
let statuses: MonitoringStatus[] = [];
let detail: MonitoringDetail;

const asDetail = (status: MonitoringStatus, extra: Partial<MonitoringDetail> = {}): MonitoringDetail => ({
  ...status,
  primary_assets: [],
  unknown_primary_assets: [],
  revision: 3,
  held_events: 0,
  ...extra,
});

beforeEach(() => {
  vi.clearAllMocks();
  organizations = [VAULT, MAIL];
  statuses = [OFF, { ...OFF, organization_id: "t2", blocked_by: "not_linked" }];
  detail = asDetail(OFF);
  get.mockImplementation(async (path: string) => {
    if (path === "/organizations") return organizations;
    if (path === "/organizations/monitoring") return statuses;
    if (path === "/organizations/t1/monitoring" || path === "/organizations/t2/monitoring") return detail;
    if (path.endsWith("/monitoring/preview")) return { window_days: 30, reports: 12400, incidents: 1, capped: false };
    if (path === "/organization") return { profile: { primary_assets: [{ name: "Secrets vault" }, { name: "Payroll" }] } };
    if (path.startsWith("/organizations/opencti-identities/")) return { id: "identity--1", name: "Vault Co Inc", aliases: [], organization_type: "vendor" };
    throw new Error(`unexpected GET ${path}`);
  });
});

const show = (props: { readOnly?: boolean } = {}) =>
  renderWithProviders(
    <MemoryRouter>
      <TrackedOrganizations {...props} />
    </MemoryRouter>,
  );

async function open(name: string) {
  show();
  await screen.findAllByTestId("settings.organizations.row");
  fireEvent.click(screen.getByRole("button", { name: `Edit ${name}` }));
  return screen.findByRole("dialog");
}

const theSwitch = () => screen.findByRole("switch", { name: "Monitor this organization" });

describe("the monitoring of a tracked organization", () => {
  it("says what it would bring, then is saved with the form and closes once connected", async () => {
    patch.mockImplementation(async () => {
      detail = asDetail(CONNECTED);
      return { ...VAULT, monitoring: "on" };
    });
    await open("Vault Co");
    expect((await screen.findByTestId("settings.organizations.monitoring-preview")).textContent).toBe(
      "12.4K reports and 1 incident named it in OpenCTI in the last 30 days.",
    );
    fireEvent.click(await theSwitch());
    expect(patch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(patch.mock.calls[0]).toEqual([
      "/organizations/t1",
      { name: "Vault Co", relationship: "provider", criticality: "critical", opencti_organization_id: "identity--1", monitoring: "on" },
    ]);
  });

  it("stays open on OpenCTI's own error when the trigger was refused, and never says connected", async () => {
    patch.mockImplementation(async () => {
      organizations = [{ ...VAULT, monitoring: "on" }, MAIL];
      detail = asDetail(REFUSED);
      return organizations[0];
    });
    const dialog = await open("Vault Co");
    fireEvent.click(await theSwitch());
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByTestId("settings.organizations.monitoring-detail-state").getAttribute("data-state")).toBe("error"));
    expect(within(dialog).getByText(/Forbidden by OpenCTI/)).toBeTruthy();
    expect(within(dialog).queryByText("Connected")).toBeNull();
  });

  it.each([
    ["trigger_missing", "/ctem/inventory/business", "The trigger was deleted in OpenCTI. Turn monitoring off and save, then turn it on again to create it.", null],
    ["trigger_not_watching", "/ctem/inventory/business", "The trigger in OpenCTI no longer watches this organization. Turn monitoring off and save, then turn it on again to add the organization back.", null],
    ["no_answer", "/integrations", "OpenCTI did not answer in time. Check that OpenCTI is reachable, then open this window again.", "Open integrations"],
  ] as const)("says %s found by the read, and the list follows", async (reason_code, fix_route, text, link) => {
    organizations = [{ ...VAULT, monitoring: "on" }, MAIL];
    statuses = [CONNECTED];
    detail = asDetail({ ...CONNECTED, state: "error", reason_code, fix_route });
    const dialog = await open("Vault Co");
    expect(await within(dialog).findByText(text)).toBeTruthy();
    expect(within(dialog).queryByRole("link")?.textContent ?? null).toBe(link);
    await waitFor(() => expect(get.mock.calls.filter(([path]) => path === "/organizations/monitoring")).toHaveLength(2));
  });

  it("cannot be turned on without a linked OpenCTI organization, and leads to the field that links it", async () => {
    detail = asDetail({ ...OFF, organization_id: "t2", blocked_by: "not_linked" });
    await open("Mail Co");
    expect((await theSwitch()).hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Choose its OpenCTI organization" }));
    expect(document.activeElement).toBe(screen.getByRole("combobox", { name: "OpenCTI organization" }));
    expect(get.mock.calls.some(([path]) => String(path).endsWith("/preview"))).toBe(false);
  });

  it.each([
    ["source_off", "The OpenCTI live listener is off.", "Turn on the OpenCTI source", "/ctem/signals/configuration/sources"],
    ["opencti_not_connected", "OpenCTI is not connected.", "Connect OpenCTI", "/integrations"],
  ] as const)("explains %s and links to the page that fixes it", async (blocked_by, text, link, route) => {
    detail = asDetail({ ...OFF, blocked_by, blocked_fix_route: route });
    await open("Vault Co");
    expect((await screen.findByTestId("settings.organizations.monitoring-blocked")).textContent).toContain(text);
    expect(screen.getByRole("link", { name: link }).getAttribute("href")).toBe(route);
  });

  it("links a primary asset at the revision it was read at, and says past events are decided again", async () => {
    detail = asDetail(OFF, { held_events: 2 });
    put.mockResolvedValue(asDetail(OFF, { primary_assets: ["Secrets vault"] }));
    patch.mockResolvedValue(VAULT);
    await open("Vault Co");
    expect(await screen.findByText(/^2 past events about it wait on the watchlist/)).toBeTruthy();
    const field = screen.getByRole("combobox", { name: "Primary assets that depend on it" });
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "secrets" } });
    fireEvent.click(await screen.findByRole("option", { name: /Secrets vault/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/organizations/t1/primary-assets", { primary_assets: ["Secrets vault"], revision: 3 }));
  });
});

describe("the past events of a linked organization", () => {
  it("are said to be decided again, never held for want of a link", async () => {
    detail = asDetail(OFF, { held_events: 2, primary_assets: ["Payroll"] });
    await open("Vault Co");
    expect(await screen.findByText(/^2 past events about it are still on the watchlist and are being decided again/)).toBeTruthy();
    expect(screen.queryByText(/no primary asset is linked/)).toBeNull();
  });
});

describe("the bulk change", () => {
  it("names what cannot be watched before, and each result after", async () => {
    post.mockResolvedValue([
      { ...CONNECTED, name: "Vault Co", refused: null },
      { ...OFF, organization_id: "t2", name: "Mail Co", refused: "not_linked", blocked_by: "not_linked" },
    ]);
    show();
    const rows = await screen.findAllByTestId("settings.organizations.row");
    for (const row of rows) fireEvent.click(within(row).getByRole("checkbox"));
    fireEvent.click(await screen.findByRole("button", { name: "Turn on monitoring" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "Turn on the monitoring of 2 organizations?" })).toBeTruthy();
    expect(await within(dialog).findByText("It is not linked to an OpenCTI organization.")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Turn on" }));
    expect(await within(dialog).findByRole("heading", { name: "1 of 2 organizations are now monitored" })).toBeTruthy();
    expect(post.mock.calls).toHaveLength(1);
    const [path, body] = post.mock.calls[0] as [string, { organization_ids: string[]; monitoring: string }];
    expect(path).toBe("/organizations/monitoring");
    expect([...body.organization_ids].sort()).toEqual(["t1", "t2"]);
    expect(body.monitoring).toBe("on");
    expect(within(dialog).getByText("Connected")).toBeTruthy();
  });

  it("is not offered to a reader", async () => {
    show({ readOnly: true });
    const [row] = await screen.findAllByTestId("settings.organizations.row");
    expect(within(row).queryByRole("checkbox")).toBeNull();
  });
});
