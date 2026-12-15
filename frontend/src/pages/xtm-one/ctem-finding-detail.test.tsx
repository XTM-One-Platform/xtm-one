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

  it("links the OpenCRQ page of a pushed finding in a new tab (#5596)", () => {
    const url = "https://ocrq.example.com/tenant-1/findings/ev-9/overview";
    state.data = { ...FINDING, opencrq: { url } };
    renderPage();
    const link = screen.getByTestId("ctem-finding-open-in-opencrq");
    expect(link.getAttribute("href")).toBe(url);
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.textContent).toContain("Open in OpenCRQ");
  });

  it("draws the OpenCRQ pivot as a header button, not an inline link (UX round 1 on #5656, B1)", () => {
    state.data = { ...FINDING, opencrq: { url: "https://ocrq.example.com/t/findings/ev-9/overview" } };
    renderPage();
    const link = screen.getByTestId("ctem-finding-open-in-opencrq");
    expect(link.tagName).toBe("A");
    expect(link.getAttribute("data-appearance")).toBe("button");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    // UX round 2: the button sits in the title-line box that centres it on the title (lab: centre 134 = title centre).
    expect(link.parentElement?.getAttribute("data-testid")).toBe("ctem-finding-header-actions-line");
  });

  it("says the finding is gone when the read fails", () => {
    state.data = undefined;
    state.isError = true;
    renderPage();
    expect(screen.getByText("Finding not found")).toBeTruthy();
  });
});
