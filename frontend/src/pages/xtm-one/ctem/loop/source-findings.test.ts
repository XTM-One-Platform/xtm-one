// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { ExposureFindingRow } from "@/hooks/api/useCtemSignalsApi";
import { exposureSourceFindingsUrl } from "@/hooks/api/useCtemSignalsApi";
import { nonEmptyColumns } from "./source-findings";

const row = (over: Partial<ExposureFindingRow> = {}): ExposureFindingRow => ({
  id: "f1",
  source_provider: "opencti",
  integration_id: "i-1",
  asset_key: "host-1",
  finding_key: "CVE-2026-0001",
  kind: "vulnerability",
  severity: null,
  cvss: null,
  kev: null,
  state: "open",
  fixed_at: null,
  title: "A flaw",
  source_link: null,
  trigger_path: null,
  first_seen_at: null,
  last_seen_at: null,
  case: null,
  ...over,
});

const COLUMNS = ["finding", "kind", "trigger_path", "severity", "asset", "case", "last_seen"].map((key) => ({ key }));

describe("the source page's Findings table (#5213)", () => {
  it("leaves out the columns no row of the page fills", () => {
    expect(nonEmptyColumns(COLUMNS, [row()]).map((c) => c.key)).toEqual(["finding", "kind", "asset", "last_seen"]);
  });

  it("keeps a column one row fills", () => {
    const rows = [row(), row({ id: "f2", severity: "high", case: { id: "c", title: "Patch", state: "new" } })];
    expect(nonEmptyColumns(COLUMNS, rows).map((c) => c.key)).toEqual(["finding", "kind", "severity", "asset", "case", "last_seen"]);
  });

  it("keeps every column while the page has no row", () => {
    expect(nonEmptyColumns(COLUMNS, [])).toEqual(COLUMNS);
  });

  it("asks the API for one source, its sort, its page and its filters", () => {
    const url = exposureSourceFindingsUrl({
      provider: "opencti",
      integrationId: "i-1",
      q: "edge",
      states: ["open"],
      kinds: ["vulnerability", "secret"],
      severities: [],
      sort: "severity",
      direction: "asc",
      offset: 50,
      limit: 25,
    });
    const params = new URL(url, "http://x").searchParams;
    expect(url.startsWith("/exposure-findings/by-source?")).toBe(true);
    expect(params.get("provider")).toBe("opencti");
    expect(params.get("integration_id")).toBe("i-1");
    expect(params.get("sort")).toBe("severity");
    expect(params.get("direction")).toBe("asc");
    expect(params.get("offset")).toBe("50");
    expect(params.get("limit")).toBe("25");
    expect(params.get("q")).toBe("edge");
    expect(params.getAll("state")).toEqual(["open"]);
    expect(params.getAll("kind")).toEqual(["vulnerability", "secret"]);
    expect(params.getAll("severity")).toEqual([]);
  });
});
