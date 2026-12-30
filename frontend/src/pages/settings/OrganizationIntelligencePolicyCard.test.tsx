// The Intelligence policy (#2435): the stored OpenCTI PIRs, a minimum score each, enabled in signals or not.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { IntelligencePolicyPir } from "@/hooks/api/useOrganizationContextApi";
import { draftOf, draftPatch, draftProblem, OrganizationIntelligencePolicyCard, parseMinScore } from "./OrganizationIntelligencePolicyCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

let admin = true;
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: admin }) }));

const get = vi.mocked(api.get);
const patch = vi.mocked(api.patch);

const PIR: IntelligencePolicyPir = {
  id: "row-1",
  pir_id: "pir-1",
  integration_id: null,
  name: "Ransomware on energy",
  description: "",
  pir_type: "THREAT_LANDSCAPE",
  criteria_summary: "",
  question: "",
  owner: "CTI team",
  review_cadence: "quarterly",
  primary_assets: [],
  min_score: 70,
  enabled: true,
  last_seen_at: null,
  gone_at: null,
};
const GONE: IntelligencePolicyPir = { ...PIR, id: "row-2", pir_id: "pir-2", name: "Old campaign", enabled: false, min_score: 40, gone_at: "2026-11-20T00:00:00Z" };

beforeEach(() => {
  admin = true;
  get.mockReset();
  patch.mockReset();
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/organization/intelligence-policy")) return { pirs: [PIR, GONE], total: 2 };
    if (path === "/organization") return { profile: { primary_assets: [{ name: "Payment platform" }] }, version: 3 };
    if (path === "/integrations") return [];
    throw new Error(`unexpected GET ${path}`);
  });
});

describe("Intelligence policy helpers", () => {
  it("reads the minimum as a whole number from 0 to 100", () => {
    expect(parseMinScore("80")).toBe(80);
    expect(parseMinScore(" 0 ")).toBe(0);
    expect(parseMinScore("101")).toBeNull();
    expect(parseMinScore("60.5")).toBeNull();
    expect(parseMinScore("")).toBeNull();
  });

  it("sends only what the draft changed, and refuses a bad minimum", () => {
    const draft = draftOf(PIR);
    expect(draftPatch(PIR, draft)).toEqual({});
    expect(draftPatch(PIR, { ...draft, min_score: "80", enabled: false })).toEqual({ min_score: 80, enabled: false });
    expect(draftProblem({ ...draft, min_score: "abc" })).not.toBeNull();
    expect(draftProblem(draft)).toBeNull();
  });
});

describe("OrganizationIntelligencePolicyCard", () => {
  it("lists the stored PIRs with their minimum, marks a gone PIR and needs no sync", async () => {
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    const card = await screen.findByTestId("settings.organization.intelligence-policy");
    expect(await within(card).findByText("Ransomware on energy")).toBeTruthy();
    expect(within(card).getByText("No longer in OpenCTI")).toBeTruthy();
    expect(within(card).getByText("70")).toBeTruthy();
    expect(within(card).getByText("40")).toBeTruthy();
    // An empty Primary assets cell reads "-" as the shared cells do (UX r1 A1 on #2444).
    expect(within(card).getAllByText("-").length).toBeGreaterThan(0);
    expect(get).not.toHaveBeenCalledWith(expect.stringMatching(/^\/inventory\/syncs/));
  });

  it("invites to upgrade a Community Edition OpenCTI, with no error and no empty table", async () => {
    get.mockImplementation(async (path: string) => {
      if (path.startsWith("/organization/intelligence-policy")) {
        return { pirs: [], total: 0, community_editions: [{ integration_id: "i-1", integration: "OpenCTI - SOC" }] };
      }
      if (path === "/organization") return { profile: {}, version: 1 };
      return [];
    });
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    const notice = await screen.findByTestId("settings.organization.intelligence-policy.community-edition");
    expect(within(notice).getByText("PIRs need OpenCTI Enterprise Edition")).toBeTruthy();
    expect(within(notice).getByText(/^OpenCTI - SOC runs Community Edition\./)).toBeTruthy();
    expect(within(notice).getByRole("button", { name: "Contact sales" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("keeps the stored PIRs under the invitation when one OpenCTI of two is in Community Edition", async () => {
    get.mockImplementation(async (path: string) => {
      if (path.startsWith("/organization/intelligence-policy")) {
        return { pirs: [PIR], total: 1, community_editions: [{ integration_id: "i-1", integration: "OpenCTI - SOC" }] };
      }
      if (path === "/organization") return { profile: {}, version: 1 };
      return [];
    });
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    expect(await screen.findByText("Ransomware on energy")).toBeTruthy();
    expect(screen.getByTestId("settings.organization.intelligence-policy.community-edition")).toBeTruthy();
  });

  it.each([
    ["en", "OpenCTI - Paris, OpenCTI - SOC, and OpenCTI - Tokyo run Community Edition."],
    ["fr", "OpenCTI - Paris, OpenCTI - SOC et OpenCTI - Tokyo"],
    ["es", "OpenCTI - Paris, OpenCTI - SOC y OpenCTI - Tokyo"],
    ["ja", "OpenCTI - Paris、OpenCTI - SOC、OpenCTI - Tokyo"],
  ])("names several Community Edition OpenCTIs the way %s joins a list", async (locale, names) => {
    const editions = ["OpenCTI - Paris", "OpenCTI - SOC", "OpenCTI - Tokyo"].map((integration, i) => ({ integration_id: `i-${i}`, integration }));
    get.mockResolvedValue({ pirs: [], total: 0, community_editions: editions });
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>, { locale });
    const notice = await screen.findByTestId("settings.organization.intelligence-policy.community-edition");
    expect(notice.textContent).toContain(names);
  });

  it("translates the header of the last refresh", async () => {
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>, { locale: "fr" });
    await screen.findByText("Ransomware on energy");
    expect(screen.getAllByText("Dernière actualisation").length).toBeGreaterThan(0);
    expect(screen.queryByText("Last refreshed")).toBeNull();
  });

  it("tells a reader why there is no PIR, without the action only an administrator can take", async () => {
    admin = false;
    get.mockResolvedValue({ pirs: [], total: 0, community_editions: [{ integration_id: "i-1", integration: "OpenCTI - SOC" }] });
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    const notice = await screen.findByTestId("settings.organization.intelligence-policy.community-edition");
    expect(within(notice).getByText("PIRs need OpenCTI Enterprise Edition")).toBeTruthy();
    expect(within(notice).queryByRole("button")).toBeNull();
  });

  it("disables a PIR in signals from its row switch", async () => {
    patch.mockResolvedValue({ ...PIR, enabled: false });
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    fireEvent.click(await screen.findByRole("switch", { name: "Enable Ransomware on energy in signals" }));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("/organization/intelligence-policy/row-1", { enabled: false }));
  });

  it("saves a minimum score of 80 from the edit dialog, the other fields kept", async () => {
    patch.mockResolvedValue({ ...PIR, min_score: 80 });
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    fireEvent.click(await screen.findByText("Ransomware on energy"));
    const dialog = await screen.findByTestId("settings.organization.intelligence-policy.dialog");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Minimum score" }), { target: { value: "80" } });
    fireEvent.click(within(dialog).getByTestId("settings.organization.intelligence-policy.save"));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("/organization/intelligence-policy/row-1", { min_score: 80 }));
  });

  it("reads the policy with no switch, no refresh and no Save for a reader", async () => {
    admin = false;
    renderWithProviders(<MemoryRouter><OrganizationIntelligencePolicyCard id="ip" /></MemoryRouter>);
    await screen.findByText("Ransomware on energy");
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByTestId("settings.organization.intelligence-policy.refresh")).toBeNull();
    fireEvent.click(screen.getByText("Ransomware on energy"));
    const dialog = await screen.findByTestId("settings.organization.intelligence-policy.dialog");
    expect(within(dialog).queryByTestId("settings.organization.intelligence-policy.save")).toBeNull();
  });
});
