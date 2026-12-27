/**
 * RankedBars (#6876): a rounded figure names its exact value on hover and on the
 * keyboard focus of its row, one tab stop per row; the share follows the locale.
 */
import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { RankedBars, type RankedBarItem } from "@/components/ui/charts/ranked-bars";
import { exactCount, formatCount } from "@/lib/number-format";
import { renderWithProviders } from "@/testing/providers";

function renderBars(items: RankedBarItem[], { locale = "en", total }: { locale?: string; total?: number } = {}) {
  return renderWithProviders(
    <MemoryRouter>
      <RankedBars
        items={items}
        format={(value) => formatCount(locale, value)}
        exact={(value) => exactCount(locale, value)}
        total={total}
        emptyLabel="none"
      />
    </MemoryRouter>,
    { locale },
  );
}

async function nextFrame() {
  await act(async () => {
    await new Promise((resolve) => requestAnimationFrame(() => resolve(null)));
  });
}

const tabStops = (root: HTMLElement) => root.querySelectorAll("a[href],button,[tabindex='0']");

describe("RankedBars", () => {
  it("names the exact value of a rounded figure when its row link takes the focus, with one tab stop", async () => {
    const { container } = renderBars([{ key: "shodan", label: "Shodan", value: 1_086, href: "/sources/shodan" }]);
    expect(screen.getByText("1.1K")).toBeTruthy();
    expect(tabStops(container)).toHaveLength(1);
    act(() => screen.getByRole("link").focus());
    await nextFrame();
    const tips = await screen.findAllByRole("tooltip");
    expect(tips[0].textContent).toContain("1,086");
  });

  it("opens again after the scroll its own focus caused, and closes on a later one", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "requestAnimationFrame", "cancelAnimationFrame"] });
    try {
      renderBars([{ key: "shodan", label: "Shodan", value: 1_086, href: "/sources/shodan" }]);
      const scroll = () => act(() => void document.dispatchEvent(new Event("scroll")));
      const advance = (ms: number) => act(() => void vi.advanceTimersByTime(ms));
      act(() => screen.getByRole("link").focus());
      advance(20);
      expect(screen.getAllByRole("tooltip")[0].textContent).toContain("1,086");
      scroll();
      expect(screen.queryByRole("tooltip")).toBeNull();
      advance(20);
      expect(screen.getAllByRole("tooltip")[0].textContent).toContain("1,086");
      advance(200);
      scroll();
      advance(20);
      expect(screen.queryByRole("tooltip")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("names it on hover of the figure too", async () => {
    renderBars([{ key: "shodan", label: "Shodan", value: 1_086, href: "/sources/shodan" }]);
    fireEvent.pointerMove(screen.getByText("1.1K"), { pointerType: "mouse" });
    const tips = await screen.findAllByRole("tooltip");
    expect(tips[0].textContent).toContain("1,086");
  });

  it("makes an inert row with a rounded figure one tab stop", async () => {
    const { container } = renderBars([{ key: "gone", label: "Deleted agent", value: 1_086 }]);
    const stops = tabStops(container);
    expect(stops).toHaveLength(1);
    act(() => (stops[0] as HTMLElement).focus());
    await nextFrame();
    const tips = await screen.findAllByRole("tooltip");
    expect(tips[0].textContent).toContain("1,086");
  });

  it("names a rounded detail and a rounded value in the one tooltip of the row", async () => {
    const { container } = renderBars([
      { key: "ann", label: "Ann", value: 1_234_567, detail: "12.3K conversations", detailExact: "12,345 conversations" },
    ]);
    const stops = tabStops(container);
    expect(stops).toHaveLength(1);
    act(() => (stops[0] as HTMLElement).focus());
    await nextFrame();
    const tips = await screen.findAllByRole("tooltip");
    expect(tips[0].textContent).toContain("12,345 conversations");
    expect(tips[0].textContent).toContain("1,234,567");
  });

  it("reaches a row whose detail alone is rounded", async () => {
    const { container } = renderBars([{ key: "ann", label: "Ann", value: 921, detail: "1.1K users", detailExact: "1,086 users" }]);
    const stops = tabStops(container);
    expect(stops).toHaveLength(1);
    act(() => (stops[0] as HTMLElement).focus());
    await nextFrame();
    const tips = await screen.findAllByRole("tooltip");
    expect(tips[0].textContent).toContain("1,086 users");
  });

  it("opens no tooltip and adds no tab stop for an exact figure", async () => {
    const { container } = renderBars([
      { key: "link", label: "Censys", value: 921, href: "/sources/censys" },
      { key: "inert", label: "Other", value: 12 },
    ]);
    expect(tabStops(container)).toHaveLength(1);
    act(() => screen.getByRole("link").focus());
    await nextFrame();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("writes the share in the reader's locale, a tiny one included", () => {
    renderBars(
      [
        { key: "a", label: "A", value: 9_870 },
        { key: "b", label: "B", value: 4 },
      ],
      { locale: "fr", total: 10_000 },
    );
    expect(screen.getByText(/^98,7\s%$/)).toBeTruthy();
    expect(screen.getByText(/^<0,1\s%$/)).toBeTruthy();
  });
});
