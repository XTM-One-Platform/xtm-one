// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";

import { gateRowDetail } from "./case-gates";
import { caseEventIcon } from "./case-icons";

// The test translator returns the English text with its values filled in.
const t = (id: string, values?: Record<string, string | number>) =>
  id.replace(/\{(\w+)\}/g, (whole, name: string) => (values && name in values ? String(values[name]) : whole));

describe("a gate row of the case History (#4777, UX round 1 on #4813, B1)", () => {
  it("names the outcome of a cancelled gate on the row itself", () => {
    expect(gateRowDetail({ from: "ctem.mobilize", to: "cancelled" }, t)).toBe(
      "Mobilize: create the tickets, notify the owners, hand over the prepared change · Cancelled",
    );
  });

  it("keeps the gate alone for every other outcome", () => {
    expect(gateRowDetail({ from: "ctem.mobilize", to: "answered" }, t)).toBe(
      "Mobilize: create the tickets, notify the owners, hand over the prepared change",
    );
    expect(gateRowDetail({ from: null, to: "cancelled" }, t)).toBe("");
  });

  it("draws a cancelled gate with the ban icon, never the check of a passed gate", () => {
    expect(caseEventIcon("gate", "cancelled")).toBe("ban");
    expect(caseEventIcon("gate", "passed_automatically")).toBe("badge-check");
    expect(caseEventIcon("gate")).toBe("badge-check");
  });
});
