// SPDX-License-Identifier: Apache-2.0
// The period badge rounds its change; its tooltip names the exact change and the exact previous value (#6876).

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { DiffBadge } from "@/components/ui/diff-badge";
import { exactUsd, formatUsd } from "@/pages/analytics/format";
import { renderWithProviders } from "@/testing/providers";

async function tipOf(text: string): Promise<string> {
  await userEvent.setup().hover(screen.getByText(text));
  return (await screen.findByRole("tooltip")).textContent ?? "";
}

describe("DiffBadge", () => {
  it("names the exact change and previous value behind a rounded count", async () => {
    renderWithProviders(<DiffBadge current={1_247_834} previous={1_000_000} label="vs previous 30 days" />);
    const tip = await tipOf("+248K");
    expect(tip).toContain("+247,834");
    expect(tip).toContain("Was 1,000,000 vs previous 30 days");
  });

  it("names the exact amounts through the caller's own unit", async () => {
    renderWithProviders(<DiffBadge current={1_234.5} previous={3_000.25} label="vs previous 30 days" formatter={formatUsd} exact={exactUsd} />);
    const tip = await tipOf("-$1.8K");
    expect(tip).toContain("-$1,765.75");
    expect(tip).toContain("Was $3,000.25 vs previous 30 days");
  });

  it("does not repeat a change the badge already writes whole", async () => {
    renderWithProviders(<DiffBadge current={12} previous={5} label="vs previous 30 days" />);
    expect(await tipOf("+7")).not.toContain("+7");
  });
});
