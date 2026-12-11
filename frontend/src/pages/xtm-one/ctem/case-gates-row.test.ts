// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";

import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import { AUTONOMY_ICON, AUTONOMY_LABEL, auditRows, groupByPhase } from "@/lib/ctem-case-audit";
import { gateRowDetail } from "./case-gates";
import { caseEventIcon } from "./case-icons";

const t = (id: string) => id;

function gate(at: string, from: string, to: string, extra: Partial<CtemCaseEvent> = {}): CtemCaseEvent {
  return {
    at,
    kind: "gate",
    from,
    to,
    phase: "remediation",
    autonomy: to === "cancelled" ? "system" : "validated_by_policy",
    actor: "system",
    actor_type: "system",
    ...extra,
  } as CtemCaseEvent;
}

describe("a gate row of the case History (#4777, UX round 2 on #4813, B1)", () => {
  it("keeps the Action text to the gate alone, whatever the outcome", () => {
    const label = "Mobilize: create the tickets, notify the owners, hand over the prepared change";
    expect(gateRowDetail({ from: "ctem.mobilize" }, t)).toBe(label);
    expect(gateRowDetail({ from: null }, t)).toBe("");
  });

  it("names a cancelled gate in its Autonomy chip, Cancelled with the ban icon", () => {
    const [row] = auditRows([gate("2026-12-11T05:00:00Z", "ctem.mobilize", "cancelled")], []);
    expect(row.autonomy).toBe("cancelled");
    expect(AUTONOMY_LABEL[row.autonomy]).toBe("Cancelled");
    expect(AUTONOMY_ICON[row.autonomy]).toBe("ban");
  });

  it("keeps the served class of every other gate outcome", () => {
    const [row] = auditRows([gate("2026-12-11T05:00:00Z", "ctem.mobilize", "passed_automatically")], []);
    expect(row.autonomy).toBe("validated_by_policy");
  });

  it("counts a cancelled gate in the phase summary, never as System", () => {
    const rows = auditRows(
      [
        gate("2026-12-11T05:00:00Z", "ctem.mobilize", "cancelled"),
        gate("2026-12-11T04:00:00Z", "ctem.decide", "cancelled"),
      ],
      [],
    );
    const [group] = groupByPhase(rows);
    expect(group.counts.cancelled).toBe(2);
    expect(group.counts.system).toBe(0);
  });

  it("draws a cancelled gate with the ban icon, never the check of a passed gate", () => {
    expect(caseEventIcon("gate", "cancelled")).toBe("ban");
    expect(caseEventIcon("gate", "passed_automatically")).toBe("badge-check");
    expect(caseEventIcon("gate")).toBe("badge-check");
  });
});
