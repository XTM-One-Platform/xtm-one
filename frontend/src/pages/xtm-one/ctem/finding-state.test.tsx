// SPDX-License-Identifier: Apache-2.0

// #5287: one Finding state column for every findings table: visible by default, sorted open first, exported, a status
// chip whose tooltip dates the fix, and a filter in the lifecycle order.
import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import { findingStateColumn, findingStateFilter } from "./finding-state";
import { FindingStateChip } from "./finding-state-chip";
import { findingStateRank } from "./finding-state-model";

const t = (key: string) => key;

describe("finding state", () => {
  it("is a column drawn by default, never behind Columns, sorted and exported", () => {
    const column = findingStateColumn<{ state: string; fixed_at: string | null }>(t);
    expect(column.key).toBe("state");
    expect(column.header).toBe("Finding state");
    expect(column.defaultHidden).toBeUndefined();
    expect(column.hideable).toBeUndefined();
    expect(column.csv?.({ state: "fixed", fixed_at: "2026-12-12T10:00:00Z" })).toBe("fixed");
    expect(column.sortValue?.({ state: "open", fixed_at: null })).toBe(0);
    expect(column.sortValue?.({ state: "fixed", fixed_at: null })).toBe(3);
  });

  it("ranks open first, fixed after what its source dropped, and an unknown state last", () => {
    expect(["fixed", "open", "deleted", "ignored", "other"].map(findingStateRank)).toEqual([3, 0, 2, 1, 4]);
  });

  it("filters every state in the lifecycle order", () => {
    const filter = findingStateFilter(t);
    expect(filter.key).toBe("state");
    expect(filter.ordered).toBe(true);
    expect(filter.options?.map((o) => o.value)).toEqual(["open", "ignored", "deleted", "fixed"]);
  });

  it("says an ignored finding is no fix, never Fixed (#6858)", async () => {
    renderWithProviders(<FindingStateChip finding={{ state: "ignored", fixed_at: null, ended_at: "2026-12-12T10:00:00Z" }} />);
    const chip = screen.getByTestId("ctem-finding-state");
    expect(chip).toHaveAttribute("data-state", "ignored");
    expect(chip).toHaveTextContent("Ignored");
    fireEvent.focus(chip);
    expect((await screen.findAllByText(/Ignored at the source on .*: no fix is proven/)).length).toBeGreaterThan(0);
  });

  it("draws open and fixed as distinct chips, never the case state words", () => {
    renderWithProviders(
      <>
        <FindingStateChip finding={{ state: "open", fixed_at: null }} />
        <FindingStateChip finding={{ state: "fixed", fixed_at: "2026-12-12T10:00:00Z" }} />
      </>,
    );
    const chips = screen.getAllByTestId("ctem-finding-state");
    expect(chips.map((c) => c.getAttribute("data-state"))).toEqual(["open", "fixed"]);
    // The finding's own keys, never the case state's ("Resolved") nor the generic "Open (status)".
    expect(chips[0].textContent).toBe("Open (finding)");
    expect(chips[1].textContent).toBe("Fixed (finding)");
    expect(screen.queryByText("Resolved")).toBeNull();
  });
});
