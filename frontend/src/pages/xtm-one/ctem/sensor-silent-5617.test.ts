// SPDX-License-Identifier: Apache-2.0

/**
 * #5617: a check-in is not sensor activity. The asset page and the case trace read a silent EDR sensor
 * (Defender NoSensorData) from the record fields and the blind spot evidence, never from the check-in date.
 */
import { describe, expect, it } from "vitest";
import type { AssetSourceRecord } from "@/hooks/api/useInventoryApi";
import { silentSensorLines, silentSensors } from "./AssetOverview";
import { sensorFacts } from "./loop/SignalLoopTrace";

function record(fields: Record<string, unknown>, id = "m1", source = "defender"): AssetSourceRecord {
  return { source, external_id: id, identifiers: {}, fields, last_seen: "2026-12-15T10:00:00+00:00" };
}

describe("silent EDR sensor (#5617)", () => {
  it("lists only the records whose sensor is silent, with the last activity when known", () => {
    const out = silentSensors([
      record({ sensor_status: "silent", sensor_active_at: "2026-11-02T08:00:00+00:00" }, "a"),
      record({ sensor_status: "silent" }, "b"),
      record({ sensor_status: "active", sensor_active_at: "2026-12-15T10:00:00+00:00" }, "c"),
      record({}, "d"),
    ]);
    expect(out.map(({ record: r, since }) => [r.external_id, since])).toEqual([
      ["a", "2026-11-02T08:00:00+00:00"],
      ["b", ""],
    ]);
  });

  it("names the source on each silent line, so two silent EDRs never read as two identical lines (UX round 1 B1)", () => {
    const t = (text: string, values?: Record<string, string>) => text.replace("{date}", values?.date ?? "");
    const lines = silentSensorLines(
      [
        record({ sensor_status: "silent", sensor_active_at: "2026-10-20T07:30:00+00:00" }, "a", "defender"),
        record({ sensor_status: "silent", sensor_active_at: "2026-11-02T08:00:00+00:00" }, "b", "crowdstrike"),
      ],
      t,
      (value) => value.slice(0, 10),
    );
    expect(lines.map((l) => l.source)).toEqual(["defender", "crowdstrike"]);
    expect(lines[0].sourceName).not.toEqual("");
    expect(lines[1].sourceName).not.toEqual("");
    expect(lines[0].sourceName).not.toEqual(lines[1].sourceName);
    expect(lines[0].sentence).toContain("2026-10-20");
    expect(lines[1].sentence).toContain("2026-11-02");
  });

  it("reads a silent sensor fact from the coverage pass evidence only", () => {
    expect(
      sensorFacts({ event: "sensor_coverage_gap", sensor_status: "silent", check_in_at: "2026-12-15T10:00:00+00:00" }),
    ).toEqual({ checkIn: "2026-12-15T10:00:00+00:00", activeAt: null });
    expect(
      sensorFacts({
        event: "sensor_coverage_gap",
        sensor_status: "silent",
        check_in_at: "2026-12-15T10:00:00+00:00",
        sensor_last_seen_at: "2026-11-02T08:00:00+00:00",
      }),
    ).toEqual({ checkIn: "2026-12-15T10:00:00+00:00", activeAt: "2026-11-02T08:00:00+00:00" });
    expect(sensorFacts({ event: "sensor_coverage_gap", sensor_last_seen_at: "2026-11-02", days_silent: 40 })).toBeNull();
    expect(sensorFacts({ event: "asset_stale", sensor_status: "silent" })).toBeNull();
    expect(sensorFacts(null)).toBeNull();
  });
});
