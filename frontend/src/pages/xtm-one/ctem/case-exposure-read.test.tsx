// SPDX-License-Identifier: Apache-2.0
// #5355: the Exposure tile of the case header is a button opening what was read for the verdict.

import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { CtemCaseDetail, CtemCaseExposureRead } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseAttentionNow } from "./CaseAttentionNow";

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useMe: () => ({ data: { id: "u1" } }),
  useUserDirectory: () => ({ data: [] }),
}));
vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => ({ decide: false, configure: false }) }));

const NOW = Date.parse("2026-12-13T12:00:00Z");

function threatCase(read: CtemCaseExposureRead | null | undefined): CtemCaseDetail {
  return {
    id: "c-5355",
    title: "Threat case",
    remediation_kind: "investigate",
    priority: "low",
    state: "new",
    open_issue_count: 1,
    restricted_count: 0,
    primary_asset_count: 0,
    asset_count: 0,
    owner_user_id: null,
    due_at: null,
    created_at: "2026-12-12T12:00:00Z",
    updated_at: "2026-12-13T10:00:00Z",
    state_since: "2026-12-13T10:00:00Z",
    signal_types: ["relevant_threat"],
    trigger_path: "relevant_threat",
    keys: [],
    issues: [],
    history: [],
    scoping: { verdict: "unproven", score: 61, bar: 50, at: "2026-12-13T09:00:00Z" },
    exposure_read: read,
  } as unknown as CtemCaseDetail;
}

const render = (c: CtemCaseDetail) =>
  renderWithProviders(
    <MemoryRouter>
      <CaseAttentionNow c={c} now={NOW} onChanged={() => undefined} />
    </MemoryRouter>,
  );

describe("the Exposure tile (#5355)", () => {
  it("is a button; its panel lists each source read with its window and result, and the sources not readable with why", () => {
    render(
      threatCase({
        recorded: true,
        at: "2026-12-13T09:00:00Z",
        sources: [
          { name: "Endpoint hunt", read_at: "2026-12-13T08:40:00Z", window: "30 days", result: "no hit" },
          { name: "Asset inventory", read_at: null, window: null, result: "no asset runs the targeted software" },
        ],
        unreadable: [{ name: "Mail tables", reason: "not collected by the endpoint product" }],
      }),
    );
    const tile = within(screen.getByTestId("ctem-case-why-tile-exposure")).getByTestId("ctem-case-exposure-read");
    expect(tile.tagName).toBe("BUTTON");
    expect(tile).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(tile);
    const panel = screen.getByTestId("ctem-case-exposure-read-panel");
    const sources = within(panel).getAllByTestId("ctem-case-exposure-source");
    expect(sources).toHaveLength(2);
    expect(sources[0]).toHaveTextContent("Endpoint hunt: no hit");
    // One catalog sentence joins the period and the read time (UX round 1, B1): never a hard-coded comma.
    expect(sources[0]).toHaveTextContent(/over 30 days, read \S/);
    expect(sources[1]).toHaveTextContent("Asset inventory: no asset runs the targeted software");
    expect(within(panel).getByText("2 sources read")).toBeInTheDocument();
    expect(within(panel).getByTestId("ctem-case-exposure-unreadable")).toHaveTextContent("Mail tables: not collected by the endpoint product");
    expect(within(panel).getByText("1 source not readable")).toBeInTheDocument();
  });

  it("a verdict recorded before the read was structured says the sources were not recorded", () => {
    render(threatCase({ recorded: false, at: "2026-12-13T09:00:00Z", sources: [], unreadable: [] }));
    fireEvent.click(screen.getByTestId("ctem-case-exposure-read"));
    expect(screen.getByTestId("ctem-case-exposure-read-none")).toHaveTextContent("Sources not recorded");
    expect(screen.queryByTestId("ctem-case-exposure-source")).toBeNull();
  });

  it("an older API without the field still draws the tile and says not recorded", () => {
    render(threatCase(undefined));
    fireEvent.click(screen.getByTestId("ctem-case-exposure-read"));
    expect(screen.getByTestId("ctem-case-exposure-read-none")).toBeInTheDocument();
  });
});
