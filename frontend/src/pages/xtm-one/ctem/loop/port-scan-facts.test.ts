// SPDX-License-Identifier: Apache-2.0

// #6698: an asset OpenAEV listed waits for a port scan, and its trace says what the scans already read.
import { describe, expect, it } from "vitest";

import { nextStepSentence, signalStateLabel } from "./DecisionReason";
import { portScanFacts } from "./port-scan-facts";

const t = (id: string) => id;
const held = { outcome: "to_validate", reason_code: "exposure_not_confirmed", reason_params: {} };

describe("a listed asset with no conclusive port scan (#6698)", () => {
  it("reads as waiting, never as unmatched", () => {
    expect(signalStateLabel("to_validate", held)).toBe("Waiting for a port scan");
    expect(signalStateLabel("to_validate", { outcome: "to_validate", reason_code: "version_not_verified" })).toBe("Unmatched");
    expect(nextStepSentence(held, t)).toBe("Becomes a case once OpenAEV finds a port open on it");
  });

  it("draws the scans read, the newest first, and drops an unknown shape", () => {
    const facts = portScanFacts({
      port_scan_reads: [
        { result: "no_answer", read_at: "2026-12-25T02:00:00Z", protocols: ["tcp"], count: 1000 },
        { result: "none_open", read_at: "2026-12-26T02:00:00Z", protocols: ["tcp", "udp"], count: 1000 },
        { result: "other", read_at: "2026-12-26T03:00:00Z" },
        null,
      ],
    });
    expect(facts.map((fact) => fact.at)).toEqual(["2026-12-26T02:00:00Z", "2026-12-25T02:00:00Z"]);
    expect(facts[0]?.params).toEqual({ count: 1000, protocols: "TCP, UDP" });
    expect(portScanFacts({})).toEqual([]);
    expect(portScanFacts(null)).toEqual([]);
  });
});
