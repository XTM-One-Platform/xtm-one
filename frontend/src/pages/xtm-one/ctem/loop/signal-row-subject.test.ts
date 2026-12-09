// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { signalLensLabel, signalSubjectText } from "./signal-row-subject";

const cve = { kind: "vulnerability", ref: "CVE-2026-1", label: "CVE-2026-1" };

describe("a CVE's world and inside signals in the Signals list (#4439)", () => {
  it("names the product family on the inside row only", () => {
    const world = signalSubjectText({ subject: cve, lens: "world", evidence: {} });
    const inside = signalSubjectText({ subject: cve, lens: "inside", evidence: { software: ["dcs for windows"] } });
    expect(world).toBe("CVE-2026-1");
    expect(inside).toBe("CVE-2026-1 · dcs for windows");
    expect(world).not.toBe(inside);
  });

  it("keeps the subject alone without a product, or when the product is the subject", () => {
    expect(signalSubjectText({ subject: cve, lens: "inside", evidence: {} })).toBe("CVE-2026-1");
    expect(signalSubjectText({ subject: { ...cve, label: "" }, lens: "inside", evidence: { software: ["cve-2026-1"] } })).toBe("CVE-2026-1");
    expect(signalSubjectText({ subject: cve, lens: "world", evidence: { software: ["dcs for windows"] } })).toBe("CVE-2026-1");
  });

  it("reads each lens as a word, an unknown one as stored", () => {
    expect([signalLensLabel("world"), signalLensLabel("inside"), signalLensLabel("outside")]).toEqual(["World", "Inside", "Outside"]);
    expect(signalLensLabel("other")).toBe("other");
  });
});
