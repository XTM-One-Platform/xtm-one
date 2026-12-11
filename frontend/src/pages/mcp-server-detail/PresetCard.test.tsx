// A preset card clamps its description to two lines with the shared
// TruncatedText: a description that fits is plain text (no tab stop, no
// tooltip), and only one the clamp cuts becomes a tab stop whose focus opens
// the whole text in a tooltip (UX rounds 1 and 2 on xtm-one #4729, B1).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { PresetPicker } from "./PresetCard";

const QUOTAPATH = "Compensation plans, quotas, attainment and earnings.";

function renderPicker() {
  renderWithProviders(<PresetPicker onSelectPreset={() => undefined} onSelectCustom={() => undefined} />);
  return screen.getByText(QUOTAPATH);
}

async function nextFrame() {
  await act(async () => {
    await new Promise((resolve) => requestAnimationFrame(() => resolve(null)));
  });
}

describe("PresetPicker descriptions", () => {
  beforeEach(() => vi.restoreAllMocks());
  afterEach(() => vi.restoreAllMocks());

  it("a description that fits its two lines has no tab stop and no tooltip", async () => {
    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(36);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(36);
    const description = renderPicker();
    expect(description.getAttribute("tabindex")).toBeNull();
    fireEvent.focus(description);
    await nextFrame();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("a description the clamp cuts is a tab stop whose focus shows the whole text", async () => {
    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(72);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(36);
    const description = renderPicker();
    expect(description.getAttribute("tabindex")).toBe("0");
    act(() => description.focus());
    fireEvent.focus(description);
    await nextFrame();
    const tips = await screen.findAllByRole("tooltip");
    expect(tips[0].textContent).toContain(QUOTAPATH);
  });
});
