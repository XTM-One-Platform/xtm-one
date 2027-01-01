// Why a source a finished run never reached is not offered again.

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { ContinuationOffer } from "@/types";
import { ContinuationPanel } from "./ContinuationPanel";

let offer: ContinuationOffer;
vi.mock("@/hooks/api/useInvestigationApi", () => ({
  useContinuationOffer: () => ({ data: offer, isLoading: false }),
  useStartContinuation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useAiDisabled", () => ({ useAiActionDisabled: () => false }));

describe("ContinuationPanel withheld sources", () => {
  it.each([
    ["public_lookups_off", "public lookups are off"],
    ["unreadable_address", "its stored address cannot be read"],
  ])("says why for %s", (reason, message) => {
    offer = {
      investigation_id: "run-1",
      subject_value: "192.0.2.1",
      subject_type: "ip",
      available: false,
      blocked_reason: "nothing_addressable",
      spent: 1,
      chain_depth: 1,
      remaining_allowance: 39,
      chain_max: 40,
      pack_labels: {},
      steps: [],
      withheld: [["RDAP registration (IP)", reason]],
      coverage: {
        queried: 1,
        unqueried: 1,
        findings: 0,
        empty: 1,
        failed: 0,
        packs_reached: [],
        packs_untouched: [],
      },
    };
    renderWithProviders(<ContinuationPanel investigationId="run-1" enabled />);

    const row = screen.getByText("RDAP registration (IP)").closest("li");
    expect(row?.textContent).toContain(message);
  });
});
