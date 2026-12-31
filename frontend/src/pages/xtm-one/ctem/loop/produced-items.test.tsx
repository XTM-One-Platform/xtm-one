// #7468: a source says what it produces, one tile and one icon per item, each with its own count.
import { ICON_NAMES } from "@filigran/design-system";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { CtemAddedSource } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";
import { itemsOfSource, PRODUCED_ITEM_LABEL, producedInventoryHref, producedItemIcon, producedItemLabel, producedSignalsHref } from "./produced-items";
import { ProducedCard, ProducedIcons } from "./ProducedItems";
import { PATH_ICON } from "./signal-sources";

const OPENCTI: CtemAddedSource = {
  provider: "opencti",
  integration_id: "i-1",
  name: "OpenCTI prod",
  status: "connected",
  paused: false,
  state: "reading",
  kinds: ["vulnerability", "threat", "assets", "cryptography"],
  produces: [
    { item: "vulnerability", paths: ["new_vulnerability"], on: false, signals_30d: 0, last_signal_at: null },
    { item: "threat", paths: ["relevant_threat"], on: true, signals_30d: 3425, last_signal_at: "2026-12-30T06:00:00+00:00" },
  ],
  inventory: [
    { item: "assets", on: true },
    { item: "cryptography", on: true },
  ],
  signals_30d: 3425,
  findings_30d: 0,
  last_seen_at: null,
  origin: "person",
  created_by: null,
  created_at: null,
  paths: ["relevant_threat"],
};

const card = (source: CtemAddedSource, onRetry = () => {}) =>
  renderWithProviders(
    <MemoryRouter>
      <ProducedCard source={source} onRetry={onRetry} />
    </MemoryRouter>,
  );
const tile = (item: string) => screen.getAllByTestId("ctem-produced-tile").find((el) => el.getAttribute("data-item") === item) as HTMLElement;

describe("what a signal source produces (#7468)", () => {
  it("gives every item a word and an icon, the icon of its path when it is one", () => {
    for (const item of Object.keys(PRODUCED_ITEM_LABEL)) {
      expect(producedItemLabel(item)).not.toBe(item);
      expect(producedItemIcon(item)).not.toBe("activity");
    }
    const icons = Object.keys(PRODUCED_ITEM_LABEL).map(producedItemIcon);
    expect(new Set(icons).size).toBe(icons.length);
    // The design system throws on a name it does not hold, which takes the whole page down.
    expect(icons.filter((name) => !(ICON_NAMES as readonly string[]).includes(name))).toEqual([]);
    expect(producedItemIcon("threat")).toBe(PATH_ICON.relevant_threat);
    // One a newer API names reads as itself.
    expect(producedItemLabel("other")).toBe("other");
  });

  it("links an item to the signals of its provider on every path of the item, over the window of its count", () => {
    const url = new URL(producedSignalsHref("shodan", { paths: ["new_exposure", "surface_drift"] }, "2026-12-01T00:00:00.000Z"), "http://x");
    expect(url.pathname).toBe("/ctem/signals");
    expect(url.searchParams.getAll("s_f_path")).toEqual(["new_exposure", "surface_drift"]);
    expect(url.searchParams.get("s_f_source")).toBe("shodan");
    expect(url.searchParams.get("recorded_since")).toBe("2026-12-01T00:00:00.000Z");
    expect(producedInventoryHref("wiz", "software")).toBe("/ctem/inventory/software?s_f_source=wiz");
    expect(producedInventoryHref("cloudflare", "cryptography")).toBeNull();
  });

  it("draws one tile per item with its own count, and says Off on one that feeds no path", () => {
    card(OPENCTI);
    expect(tile("threat").tagName).toBe("A");
    expect(tile("threat")).toHaveTextContent("Threats");
    expect(tile("threat").textContent).toMatch(/3[.,]4/);
    expect(tile("vulnerability").tagName).not.toBe("A");
    expect(tile("vulnerability")).toHaveTextContent("Off");
    expect(tile("assets").getAttribute("href")).toBe("/ctem/inventory/assets?a_f_source=opencti");
    expect(tile("cryptography").tagName).not.toBe("A");
    expect(screen.queryByTestId("ctem-signal-source-unread")).toBeNull();
  });

  it("says the signals were not read, never zero, and offers to read them again", () => {
    const retry = vi.fn();
    const produces = (OPENCTI.produces ?? []).map((row) => ({ ...row, signals_30d: null }));
    card({ ...OPENCTI, produces, signals_30d: null, signals_unread: true }, retry);
    expect(tile("threat")).toHaveTextContent("Not read");
    expect(tile("threat").textContent).not.toContain("0");
    fireEvent.click(within(screen.getByTestId("ctem-signal-source-unread")).getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();
  });

  it("draws every item there is", () => {
    const items = Object.keys(PRODUCED_ITEM_LABEL).map((item) => ({ item, on: true }));
    renderWithProviders(<ProducedIcons items={items} />);
    expect(screen.getAllByRole("img")).toHaveLength(items.length);
  });

  it("names each icon of the list, the ones that are off included", () => {
    renderWithProviders(<ProducedIcons items={itemsOfSource(OPENCTI)} />);
    expect(screen.getAllByRole("img").map((el) => el.getAttribute("aria-label"))).toEqual(["Vulnerabilities: off", "Threats", "Assets", "Cryptography"]);
  });
});
