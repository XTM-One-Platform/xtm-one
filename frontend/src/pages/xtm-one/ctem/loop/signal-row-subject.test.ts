// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { SIGNALS_NARROW_QUERY, SIGNALS_WIDE_QUERY, signalLensLabel, signalPathColumnWidth, signalSubjectText } from "./signal-row-subject";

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
    // #4514: a placeholder product (stored before the fix) is no product.
    expect(signalSubjectText({ subject: cve, lens: "inside", evidence: { software: ["n/a n/a (n/a)"] } })).toBe("CVE-2026-1");
    expect(signalSubjectText({ subject: cve, lens: "inside", evidence: { software: ["N/A"] } })).toBe("CVE-2026-1");
    expect(signalSubjectText({ subject: cve, lens: "inside", evidence: { software: ["unknown"] } })).toBe("CVE-2026-1");
  });

  it("reads each lens as a word, an unknown one as stored", () => {
    expect([signalLensLabel("world"), signalLensLabel("inside"), signalLensLabel("outside")]).toEqual(["World", "Inside", "Outside"]);
    expect(signalLensLabel("other")).toBe("other");
  });

  // UX round 1 on #4449: B1 the Signal cell reads the product whole at 1080, B2 the type grows when wide.
  it("gives Signal type width up in a narrow table and lets it grow in a wide one", () => {
    // es "Nueva vulnerabilidad publicada" is 171 px: the narrow width keeps it whole.
    expect(signalPathColumnWidth(true, false)).toBeGreaterThanOrEqual(196);
    expect(signalPathColumnWidth(false, false)).toBe(160);
    expect(signalPathColumnWidth(false, true)).toBeUndefined();
    expect(SIGNALS_NARROW_QUERY).toMatch(/max-width/);
    expect(SIGNALS_WIDE_QUERY).toMatch(/min-width/);
  });
});
