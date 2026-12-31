// SPDX-License-Identifier: Apache-2.0

// The first and last seen dates of an asset's overview (#7460): the earliest and the latest its sources give, each with
// its source; no first seen date is said as such, never replaced by another date.

import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { AssetSourceRecord, CanonicalAssetDetail } from "@/hooks/api/useInventoryApi";
import { AssetOverviewCard, seenRecord } from "./AssetOverview";

vi.mock("@/hooks/api/useAssetOwnersApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAssetOwnersApi")>()),
  useEffectiveOwners: () => ({ isLoading: false, isError: false, data: { items: {} } }),
}));

vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isAdmin: false }),
}));

const record = (source: string, first_seen: string | null, last_seen: string | null): AssetSourceRecord => ({
  source,
  external_id: `${source}-1`,
  identifiers: {},
  fields: {},
  first_seen,
  last_seen,
});

function renderCard(records: AssetSourceRecord[]) {
  const asset: CanonicalAssetDetail = {
    id: "asset-1",
    name: "srv-1",
    category: "host",
    subcategory: null,
    criticality: null,
    internet_facing: null,
    os_family: null,
    os_version: null,
    sources: records.map((r) => r.source),
    software_count: 0,
    merged_on: [],
    fields: {},
    explanation: "",
    possible_matches: [],
    records,
    software: { items: [], total: 0, offset: 0, limit: 25 },
  };
  renderWithProviders(
    <MemoryRouter>
      <AssetOverviewCard asset={asset} />
    </MemoryRouter>,
  );
  return (label: string) => screen.getAllByTestId("ctem-asset-fact").find((fact) => within(fact).queryByText(label));
}

describe("asset first and last seen", () => {
  it("shows the earliest first seen and the latest last seen, each with its source", () => {
    const fact = renderCard([
      record("defender", "2026-11-02T12:00:00Z", "2026-12-30T12:00:00Z"),
      record("crowdstrike", "2026-10-05T12:00:00Z", "2026-12-01T12:00:00Z"),
    ]);
    expect(fact("First seen")).toHaveTextContent(/Oct 5, 2026.*CrowdStrike/);
    expect(fact("Last seen")).toHaveTextContent(/Dec 30, 2026.*Defender/);
  });

  it("says that no source gives a first seen date instead of showing another one", () => {
    const fact = renderCard([record("intune", null, "2026-12-30T12:00:00Z")]);
    expect(fact("First seen")).toHaveTextContent("No source gives this date");
    expect(fact("Last seen")).toHaveTextContent(/Dec 30, 2026/);
  });

  it("compares instants, not texts, and skips an unreadable date", () => {
    const records = [
      record("defender", "2026-10-01T00:30:00+00:00", null),
      record("tanium", "2026-10-01T01:30:00+02:00", null),
      record("qualys", "soon", null),
    ];
    expect(seenRecord(records, "first_seen")?.source).toBe("tanium");
    expect(seenRecord(records, "last_seen")).toBeUndefined();
  });
});
