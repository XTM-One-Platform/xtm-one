// SPDX-License-Identifier: Apache-2.0

// An action that gives two lines (a compliance deadline at risk: its label, then the deadline
// and the endpoints) keeps both lines in the Table and in the Timeline, so the deadline stays
// visible at 1080 without hovering (UX round 5 on #3981, B2).
import { describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import type { AuditRow } from "@/lib/ctem-case-audit";
import { CaseAuditTrail } from "./CaseAuditTrail";

const EVENT: CtemCaseEvent = {
  at: "2026-12-06T04:06:00Z",
  actor: "system",
  kind: "deadline_risk",
  issue: null,
  from: null,
  to: "nist-sp-800-52r2-tls:overdue",
  reason: null,
  evidence: null,
};
const ROW: AuditRow = { kind: "event", key: "k1", at: EVENT.at, phase: "prioritization", autonomy: "system", actorType: "system", event: EVENT };
const LINES: [string, string] = ["Compliance deadline overdue: NIST SP 800-52 Rev. 2", "Jan 1, 2024, 3 endpoints"];

function renderTrail() {
  return renderWithProviders(
    <MemoryRouter>
      <CaseAuditTrail
        rows={[ROW]}
        phases={undefined}
        currentPhase={null}
        renderEvent={() => null}
        renderRun={() => null}
        actorName={() => "System"}
        actionText={() => `${LINES[0]}, ${LINES[1]}`}
        actionLines={(r) => (r.key === "k1" ? LINES : null)}
        changeText={() => null}
        personName={() => null}
        backTo="/"
      />
    </MemoryRouter>,
  );
}

describe("CaseAuditTrail two-line actions (#3975, UX round 5 B2)", () => {
  it("draws the label and the deadline line in the Table", () => {
    renderTrail();
    const lines = screen.getByTestId("ctem-audit-action-lines");
    expect(within(lines).getByText(LINES[0])).toBeInTheDocument();
    expect(within(lines).getByText(LINES[1])).toBeInTheDocument();
  });

  it("draws the same two lines in the Timeline", async () => {
    renderTrail();
    await userEvent.click(screen.getByRole("radio", { name: "Timeline" }));
    const lines = screen.getByTestId("ctem-audit-timeline-action-lines");
    expect(within(lines).getByText(LINES[0])).toBeInTheDocument();
    expect(within(lines).getByText(LINES[1])).toBeInTheDocument();
  });
});
