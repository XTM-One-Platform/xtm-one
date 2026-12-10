// The hash landing of the XTM Hub card (#3596): lands on the element named by
// the URL hash once it is drawn, through `landOnCard`, and on no other.

import { afterEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";

const land = vi.hoisted(() => ({ onCard: vi.fn() }));
vi.mock("@/lib/land-on-card", () => ({ landOnCard: land.onCard }));

import { useScrollToHash } from "./useScrollToHash";

function mount(hash: string, ready?: boolean) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={[`/page${hash}`]}>{children}</MemoryRouter>
  );
  return renderHook(({ ready: isReady }) => useScrollToHash("xtm-hub", isReady), { wrapper, initialProps: { ready } });
}

function drawCard() {
  const card = document.createElement("div");
  card.id = "xtm-hub";
  document.body.append(card);
  return card;
}

afterEach(() => {
  document.getElementById("xtm-hub")?.remove();
  land.onCard.mockReset();
});

describe("useScrollToHash", () => {
  it("lands on the element when the hash names it", () => {
    const card = drawCard();
    mount("#xtm-hub");
    expect(land.onCard).toHaveBeenCalledTimes(1);
    expect(land.onCard).toHaveBeenCalledWith(card);
  });

  it("waits for `ready`, then lands once it turns true", () => {
    const card = drawCard();
    const { rerender } = mount("#xtm-hub", false);
    expect(land.onCard).not.toHaveBeenCalled();
    rerender({ ready: true });
    expect(land.onCard).toHaveBeenCalledTimes(1);
    expect(land.onCard).toHaveBeenCalledWith(card);
  });

  it("does nothing for another anchor, or none", () => {
    drawCard();
    mount("#other");
    mount("");
    expect(land.onCard).not.toHaveBeenCalled();
  });

  it("does nothing while the element is not drawn", () => {
    mount("#xtm-hub");
    expect(land.onCard).not.toHaveBeenCalled();
  });

  it("ends the landing when the hook unmounts", () => {
    const end = vi.fn();
    land.onCard.mockReturnValue(end);
    drawCard();
    const { unmount } = mount("#xtm-hub");
    expect(end).not.toHaveBeenCalled();
    unmount();
    expect(end).toHaveBeenCalledTimes(1);
  });
});
