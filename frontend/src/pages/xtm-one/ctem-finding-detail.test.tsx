// SPDX-License-Identifier: Apache-2.0

/** One finding's page (#5596): the facts, the asset by name, every case its signals joined, each a link. */
import { screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import CtemFindingDetail from "./CtemFindingDetail";

const state: { data: unknown; isError: boolean } = { data: undefined, isError: false };

vi.mock("@/hooks/api/useCtemSignalsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemSignalsApi")>()),
  useExposureFinding: () => ({ data: state.data, isError: state.isError }),
}));

const FINDING = {
  id: "f-1",
  source_provider: "defender",
  integration_id: "i-1",
  asset_key: "e330d489",
  finding_key: "CVE-2025-55182",
  main_value: "CVE-2025-55182",
  kind: "vulnerability",
  severity: "critical",
  cvss: 10,
  kev: true,
  state: "open",
  fixed_at: null,
  title: "CVE-2025-55182 on desktop-qn6l1c3",
  source_link: null,
  trigger_path: null,
  first_seen_at: "2026-12-13T10:00:00Z",
  last_seen_at: "2026-12-14T10:00:00Z",
  asset_id: "a-1",
  asset_name: "desktop-qn6l1c3",
  case: { id: "c-1", title: "Upgrade React Server Components", state: "remediating" },
  cases: [
    { id: "c-1", title: "Upgrade React Server Components", state: "remediating" },
    { id: "c-2", title: "Isolate desktop-qn6l1c3", state: "new" },
  ],
};

function renderPage() {
  return renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/findings/f-1"]}>
      <Routes>
        <Route path="/ctem/findings/:id" element={<CtemFindingDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("CtemFindingDetail", () => {
  beforeEach(() => {
    state.data = FINDING;
    state.isError = false;
  });

  it("names the finding, links its asset by name and every case it joined (#5596)", () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "CVE-2025-55182" })).toBeTruthy();
    const page = screen.getByTestId("ctem-finding-page");
    expect(within(page).getByRole("link", { name: "desktop-qn6l1c3" }).getAttribute("href")).toBe("/ctem/inventory/assets/a-1");
    const cases = within(page).getAllByTestId("ctem-finding-detail-case-link");
    expect(cases).toHaveLength(2);
    expect(within(cases[0]).getByRole("link").getAttribute("href")).toBe("/ctem/cases/c-1");
    expect(within(cases[1]).getByRole("link").getAttribute("href")).toBe("/ctem/cases/c-2");
  });

  it("opens the finding in OpenCRQ only when XTM One pushed it there (#5596)", () => {
    renderPage();
    expect(screen.queryByTestId("ctem-finding-open-in-opencrq")).toBeNull();
    // No empty action group beside the title when there is nothing to open.
    expect(screen.queryByTestId("entity-page-header-actions")).toBeNull();
  });

  it("links the OpenCRQ page of a pushed finding with the icon-only counterpart pivot, in a new tab", () => {
    const url = "https://ocrq.example.com/tenant-1/findings/ev-9/overview";
    state.data = { ...FINDING, opencrq: { url } };
    renderPage();
    const link = screen.getByTestId("ctem-finding-open-in-opencrq");
    expect(link.getAttribute("href")).toBe(url);
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    // Sam, 15 Dec 2026: the normal counterpart icon, never a text button.
    expect(link.getAttribute("aria-label")).toBe("Open in OpenCRQ");
    expect(link.textContent).toBe("");
    expect(screen.queryByTestId("ctem-finding-open-in-openaev")).toBeNull();
  });

  it("draws one icon per product that holds the finding, OpenCRQ then OpenAEV, on the title line", () => {
    state.data = {
      ...FINDING,
      opencrq: { url: "https://ocrq.example.com/t/findings/ev-9/overview" },
      openaev: { url: "https://aev.example.com/admin/findings/aev-1" },
    };
    renderPage();
    const line = screen.getByTestId("ctem-finding-header-actions-line");
    const links = within(line).getAllByRole("link");
    expect(links.map((l) => l.getAttribute("aria-label"))).toEqual(["Open in OpenCRQ", "Open in OpenAEV"]);
    expect(links[1].getAttribute("href")).toBe("https://aev.example.com/admin/findings/aev-1");
  });

  it("shows the OpenAEV icon alone when only OpenAEV holds the finding", () => {
    state.data = { ...FINDING, openaev: { url: "https://aev.example.com/admin/findings/aev-1" } };
    renderPage();
    expect(screen.queryByTestId("ctem-finding-open-in-opencrq")).toBeNull();
    expect(screen.getByTestId("ctem-finding-open-in-openaev").getAttribute("target")).toBe("_blank");
  });

  it("opens the record at its source with an arrow next to the source name, in a new tab (#7485)", () => {
    const url = "https://github.com/acme/api/security/dependabot/7";
    state.data = { ...FINDING, source_provider: "github", source_page: { url, opens: "record" } };
    renderPage();
    const link = within(screen.getByTestId("ctem-finding-detail-provider")).getByRole("link", { name: "Open in GitHub" });
    expect(link.getAttribute("href")).toBe(url);
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    link.focus();
    expect(document.activeElement).toBe(link);
  });

  it("says the arrow opens the device when the source has no page for the finding (#7485)", () => {
    state.data = { ...FINDING, source_page: { url: "https://security.microsoft.com/machines/v2/e330d489", opens: "device" } };
    renderPage();
    const fact = screen.getByTestId("ctem-finding-detail-provider");
    expect(within(fact).getByRole("link").getAttribute("aria-label")).toMatch(/^Open the device in \S/);
  });

  it.each([null, undefined, { url: "javascript:alert(1)", opens: "record" }])("draws no arrow without a reliable address (#7485)", (source_page) => {
    state.data = { ...FINDING, source_page };
    renderPage();
    expect(within(screen.getByTestId("ctem-finding-detail-provider")).queryByRole("link")).toBeNull();
  });

  it("says the finding is gone when the read fails", () => {
    state.data = undefined;
    state.isError = true;
    renderPage();
    expect(screen.getByText("Finding not found")).toBeTruthy();
  });
});
