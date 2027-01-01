// SPDX-License-Identifier: Apache-2.0
// #6328 UX round 2 B1: the Policy funnel's outcome line says what is true. A signal parked at the case
// step after the gate passed reads "Scope gate: In scope" with the passed icon, never "Unmatched" with the
// stopped icon; any other state reads the same label as its chip.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import type { CtemSignal } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";
import { PolicyFunnel } from "./PolicyFunnel";
import funnelSource from "./PolicyFunnel.tsx?raw";

function decisionFor(reasonCode: string, outcome: string) {
  return {
    outcome,
    reason_code: reasonCode,
    reason_params: { case_key: "upgrade:microsoft/windows" },
    policy_checks: [{ rule: "cvss_min", value: 9.8, threshold: 7, passed: true }],
  } as unknown as CtemSignal["decision"];
}

describe("Policy funnel with no CVSS read (#7338)", () => {
  it("shows the severity weighed in place of the CVSS, never as a CVSS", async () => {
    const decision = {
      outcome: "case",
      policy_checks: [{ rule: "cvss_min", value: "high", threshold: 7, passed: true, source: "severity" }],
    } as unknown as CtemSignal["decision"];
    renderWithProviders(<PolicyFunnel state="confirmed" decision={decision} />);
    expect(await screen.findByText(/^No CVSS read, severity High( \(severity\))?, minimum 7$/)).toBeInTheDocument();
  });
});

describe("Policy funnel with a score no configured source gives (#7563)", () => {
  it("reads 'Not checked' and why, never 'Passed', and names the source of a score it read", async () => {
    const decision = {
      outcome: "case",
      policy_checks: [
        { rule: "cvss_min", value: 9.8, threshold: 7, passed: true, source: "vuln_intel" },
        { rule: "epss_min", value: null, threshold: 0.1, passed: true, evaluated: false },
      ],
    } as unknown as CtemSignal["decision"];
    renderWithProviders(<PolicyFunnel state="confirmed" decision={decision} />);
    expect(await screen.findByText("No connected source gives this score")).toBeInTheDocument();
    expect(screen.getByText("Not checked")).toBeInTheDocument();
    expect(screen.getByText("Vulnerability Intelligence")).toBeInTheDocument();
  });

  it("dates a score kept from the public data", async () => {
    const decision = {
      outcome: "case",
      policy_checks: [{ rule: "epss_min", value: 0.4, threshold: 0.1, passed: true, source: "public", read_at: "2026-12-20T10:00:00+00:00" }],
    } as unknown as CtemSignal["decision"];
    renderWithProviders(<PolicyFunnel state="confirmed" decision={decision} />);
    expect(await screen.findByText(/^Public data read on .*20/)).toBeInTheDocument();
  });
});

describe("Policy funnel rows (#7389 UX r1 B1)", () => {
  it("wraps a long name or value, never cuts it: each step is narrower than the one before", () => {
    expect(funnelSource).not.toMatch(/\b(truncate|text-ellipsis|line-clamp-\d+|whitespace-nowrap)\b/);
  });
});

describe("Policy funnel outcome line of a signal parked after the gate (#6328 UX r2 B1)", () => {
  it.each([
    ["upgrade_asset_not_running_product", "review"],
    ["pir_desk_hits_no_case", "to_validate"],
  ])("reads 'Scope gate: In scope', not stopped, for %s", async (reasonCode, outcome) => {
    renderWithProviders(<PolicyFunnel state="to_validate" decision={decisionFor(reasonCode, outcome)} />);
    const line = await screen.findByTestId("ctem-policy-funnel-outcome");
    expect(line).toHaveTextContent("Scope gate: In scope");
    expect(line).not.toHaveTextContent("Unmatched");
    expect(line).toHaveAttribute("data-stopped", "false");
  });

  it("keeps 'Unmatched' and the stopped icon for a signal the gate did not join", async () => {
    renderWithProviders(<PolicyFunnel state="to_validate" decision={decisionFor("subject_unresolved", "review")} />);
    const line = await screen.findByTestId("ctem-policy-funnel-outcome");
    expect(line).toHaveTextContent("Scope gate: Unmatched");
    expect(line).toHaveAttribute("data-stopped", "true");
  });
});
