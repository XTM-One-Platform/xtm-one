// SPDX-License-Identifier: Apache-2.0
// Signals and findings side by side on the signals configuration (#5598): the findings per day fill the same 30 UTC
// days as the signals chart, and Top sources by findings reads the Sources table's own figures, so they add up.
import { describe, expect, it } from "vitest";
import { findingDayTotals, findingsByDay, findingsBySource, findingsKept } from "./signals-overview-model";
import { feedsOfPath, sourcesApiSort } from "./signals-sources-model";
import type { CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";

const NOW = Date.parse("2026-12-15T10:00:00Z");

describe("signals and findings parity (#5598)", () => {
  it("counts the findings first seen per day by kind over the same 30 days, the 30 before for the delta", () => {
    const result = findingsByDay(
      [
        { day: "2026-12-15T00:00:00+00:00", kind: "vulnerability", provider: "defender", count: 4 },
        { day: "2026-12-14T00:00:00+00:00", kind: "secret", provider: "github", count: 2 },
        { day: "2026-12-14T00:00:00+00:00", kind: "unknown", provider: "x", count: 1 },
        { day: "2026-11-01T00:00:00+00:00", kind: "vulnerability", provider: "defender", count: 9 },
        { day: "2026-09-01T00:00:00+00:00", kind: "vulnerability", provider: "defender", count: 50 },
      ],
      NOW,
    );
    expect(result.days).toHaveLength(30);
    expect(result.days[0].date).toBe("2026-11-16");
    expect(result.days[29]).toMatchObject({ date: "2026-12-15", vulnerability: 4 });
    expect(result.days[28]).toMatchObject({ date: "2026-12-14", secret: 2, exposure: 1 });
    expect(result.current).toBe(7);
    expect(result.previous).toBe(9);
    expect(findingDayTotals(result.days).slice(-2)).toEqual([3, 4]);
  });

  it("ranks the sources by findings from the table's figures, so Top sources and the tile add up", () => {
    const rows = [
      { provider: "defender", findings_30d: 100 },
      { provider: "Defender", findings_30d: 44 },
      { provider: "opencti", findings_30d: 7 },
    ];
    const by = findingsBySource(rows);
    expect(by.get("defender")).toBe(144);
    expect([...by.values()].reduce((a, b) => a + b, 0)).toBe(findingsKept(rows));
  });

  it("sorts the Sources table on the signals columns through the API", () => {
    expect(sourcesApiSort({ key: "signals", direction: "desc" })).toBe("signals:desc");
    expect(sourcesApiSort({ key: "last_signal", direction: "asc" })).toBe("last_signal:asc");
  });

  it("reads a path's own count of a source not added as signals, never as findings", () => {
    const path = {
      id: "new_vulnerability",
      sources: [{ provider: "shodan", kind: "pass", bound: true, excluded: false, count_30d: 12, last_signal_at: "2026-12-14T00:00:00Z", integrations: [{ id: "s-1", name: "Shodan", status: "connected", used: true, last_delivery_at: null }] }],
    } as unknown as CtemSignalPath;
    const [feed] = feedsOfPath(path, []);
    expect(feed).toMatchObject({ signals_30d: 12, last_signal_at: "2026-12-14T00:00:00Z", findings_30d: 0, last_seen_at: null });
  });
});
