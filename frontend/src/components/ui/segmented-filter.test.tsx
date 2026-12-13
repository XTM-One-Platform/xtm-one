// SegmentedFilter counts read compact from 1,000, like the KPI cards (#5272):
// the exact value stays on hover and in the segment's accessible name.

import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { SegmentedFilter } from "./segmented-filter";

const OPTIONS = [
  { key: "all", label: "All", count: 99816 },
  { key: "big", label: "Big", count: 1_250_000 },
  { key: "mid", label: "Mid", count: 1151 },
  { key: "small", label: "Small", count: 992 },
  { key: "zero", label: "Zero", count: 0 },
  { key: "pending", label: "Pending", countPending: true },
];

function slotOf(key: string): HTMLElement | null {
  return document.querySelector(`[data-segment="${key}"] [data-count-slot="true"]`);
}

describe("SegmentedFilter counts", () => {
  it("draws thousands and millions compact, the exact value on hover and in the name", () => {
    renderWithProviders(<SegmentedFilter options={OPTIONS} value="all" onChange={() => {}} ariaLabel="State" selection="radio" />);
    expect(slotOf("all")?.textContent).toBe("99.8K");
    expect(slotOf("all")?.getAttribute("title")).toBe("99,816");
    expect(slotOf("big")?.textContent).toBe("1.3M");
    expect(slotOf("big")?.getAttribute("title")).toBe("1,250,000");
    expect(slotOf("mid")?.textContent).toBe("1.2K");
    expect(screen.getByRole("radio", { name: /^All\s?99,816$/ })).toBeTruthy();
  });

  it("draws a figure under 1,000 and zero as is, with no tooltip", () => {
    renderWithProviders(<SegmentedFilter options={OPTIONS} value="all" onChange={() => {}} ariaLabel="State" selection="radio" />);
    expect(slotOf("small")?.textContent).toBe("992");
    expect(slotOf("small")?.getAttribute("title")).toBeNull();
    expect(slotOf("zero")?.textContent).toBe("0");
    expect(screen.getByRole("radio", { name: /^Small\s?992$/ })).toBeTruthy();
  });

  it("keeps the pending placeholder, never a figure", () => {
    renderWithProviders(<SegmentedFilter options={OPTIONS} value="all" onChange={() => {}} ariaLabel="State" selection="radio" />);
    expect(slotOf("pending")).toBeNull();
    expect(document.querySelector('[data-segment="pending"] [data-count-pending="true"]')).toBeTruthy();
  });

  it("hides the compact text from the accessible name and reads the exact value instead", () => {
    renderWithProviders(<SegmentedFilter options={OPTIONS} value="all" onChange={() => {}} ariaLabel="State" selection="radio" />);
    expect(slotOf("all")?.getAttribute("aria-hidden")).toBe("true");
    expect(slotOf("all")?.nextElementSibling?.textContent).toBe("99,816");
    expect(slotOf("small")?.getAttribute("aria-hidden")).toBeNull();
  });
});

// One shared component per pattern (UX round 1 on #5277, B1): a compact figure
// with its exact value on hover is drawn by CompactFigure, never re-implemented.
describe("compact figures in components/ui", () => {
  const dir = join(process.cwd(), "src/components/ui");

  it("draws the segment count through CompactFigure", () => {
    const source = readFileSync(join(dir, "segmented-filter.tsx"), "utf8");
    expect(source).toMatch(/<CompactFigure\b/);
  });

  it("writes an exact-value title only in compact-figure.tsx", () => {
    const offenders = readdirSync(dir)
      .filter((name) => /\.tsx$/.test(name) && !/\.test\.tsx$/.test(name) && name !== "compact-figure.tsx")
      .filter((name) => /title=\{\s*(exact\w*|numbers\.exact\w*|nf\.exact\w*)/.test(readFileSync(join(dir, name), "utf8")));
    expect(offenders).toEqual([]);
  });
});
