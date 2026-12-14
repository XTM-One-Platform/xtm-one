// SPDX-License-Identifier: Apache-2.0
import { beforeAll, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MultiSelect } from "@/components/ui/multi-select";
import { renderWithProviders } from "@/testing/providers";

/**
 * An option's detail (the open findings count of a destination Source, #5173) is list text only:
 * the chip of a chosen option names the option alone, so a live figure the saved value does not
 * hold never cuts the chip (UX r1 B1 of #5176).
 */

beforeAll(() => {
  if (!("ResizeObserver" in globalThis)) {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
  }
  if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = vi.fn();
});

const OPTIONS = [
  { value: "defender", label: "Microsoft Defender XDR", detail: "4 open findings" },
  { value: "github", label: "GitHub", detail: "7 open findings" },
  { value: "xtm_one", label: "XTM One" },
];

function Picker({ selected }: { selected: string[] }) {
  return (
    <MultiSelect
      aria-label="Sources"
      options={OPTIONS}
      selected={selected}
      onChange={() => {}}
      placeholder="Every source"
      searchPlaceholder="Search sources..."
      emptyOptionsLabel="No source added yet"
      noMatchLabel="No matching sources."
    />
  );
}

describe("MultiSelect option detail", () => {
  it("names a chosen option's chip by its label alone, with no detail", () => {
    renderWithProviders(<Picker selected={["defender"]} />);
    const row = screen.getByRole("list", { name: "Sources" });
    expect(within(row).getByText("Microsoft Defender XDR")).toBeInTheDocument();
    expect(within(row).queryByText(/open findings/)).toBeNull();
    expect(screen.getByRole("button", { name: "Remove Microsoft Defender XDR" })).toBeInTheDocument();
  });

  it("shows the detail next to the label in the list", async () => {
    renderWithProviders(<Picker selected={[]} />);
    await userEvent.click(screen.getByRole("combobox", { name: "Sources" }));
    const option = await screen.findByRole("option", { name: /GitHub/ });
    expect(option).toHaveTextContent("GitHub");
    expect(option).toHaveTextContent("7 open findings");
  });
});
