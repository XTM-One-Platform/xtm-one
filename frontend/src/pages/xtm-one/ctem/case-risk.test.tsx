// The expected loss on a case (#3068): before, after (planned or re-priced) and
// loss avoided in OpenCRQ's currency, compact with the exact value on hover; a
// restricted line for a viewer who does not read OpenCRQ; left out while
// nothing is priced, unless OpenCRQ is not connected.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import { CaseLoopProvider } from "./CaseSectionReason";
import { CaseRisk } from "./CaseRisk";

const SCENARIO = "https://crq.example.test/t1/scenarios/9a1b";

describe("CaseRisk", () => {
  it("shows before, re-priced after and loss avoided in OpenCRQ's currency", () => {
    renderWithProviders(
      <CaseRisk
        risk={{
          restricted: false,
          currency: "USD",
          scenario_url: SCENARIO,
          expected_loss_before: 316000,
          expected_loss_planned: 120000,
          expected_loss_after: 98000,
          loss_avoided: 218000,
          repriced_at: "2026-11-29T16:00:00Z",
        }}
      />,
    );
    expect(screen.getByTestId("ctem-case-risk-before").textContent).toContain("$316K");
    expect(screen.getByTestId("ctem-case-risk-after").textContent).toContain("$98K");
    expect(screen.getByTestId("ctem-case-risk-after").textContent).toContain("After the re-test");
    expect(screen.getByTestId("ctem-case-risk-avoided").textContent).toContain("$218K");
    expect(screen.getByTestId("ctem-case-risk-currency").textContent).toContain("USD");
    expect(screen.getByText("$316K").getAttribute("title")).toBe("$316,000.00");
    expect(screen.getByTestId("ctem-case-risk-scenario-link").getAttribute("href")).toBe(SCENARIO);
  });

  it("shows the plan's simulated after before the re-test, with no loss avoided yet", () => {
    renderWithProviders(
      <CaseRisk risk={{ restricted: false, currency: "EUR", expected_loss_before: 50000, expected_loss_planned: 20000, expected_loss_after: null, loss_avoided: null }} />,
    );
    expect(screen.getByTestId("ctem-case-risk-after").textContent).toContain("After the plan (simulated)");
    expect(screen.getByTestId("ctem-case-risk-after").textContent).toContain("20K");
    expect(screen.getByTestId("ctem-case-risk-avoided").textContent).toContain("Known once the re-test passes");
    expect(screen.queryByTestId("ctem-case-risk-scenario-link")).toBeNull();
  });

  it("shows no figure to a viewer who does not read OpenCRQ", () => {
    renderWithProviders(<CaseRisk risk={{ restricted: true }} />);
    expect(screen.getByTestId("ctem-case-risk-restricted")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-risk-before")).toBeNull();
  });

  it("is left out while nothing is priced and OpenCRQ is connected or unknown", () => {
    renderWithProviders(<CaseRisk risk={null} />);
    expect(screen.queryByTestId("ctem-case-risk")).toBeNull();
  });

  it("says what appears, with Connect, when OpenCRQ is not connected", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseLoopProvider value={{ sources: { opencrq: false, opencti: true, openaev: true } }}>
          <CaseRisk risk={null} />
        </CaseLoopProvider>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-risk-empty")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect OpenCRQ" })).toBeInTheDocument();
  });
});
