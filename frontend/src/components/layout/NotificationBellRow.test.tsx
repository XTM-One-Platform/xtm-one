/**
 * One entry of the notification bell (#6658): a button the keyboard opens, a cut title and
 * summary read whole on focus and on hover, a longer summary expanded in the row, and
 * "Mark as read" beside the button.
 */
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderWithProviders } from "@/testing/providers";
import type { NotificationItem } from "@/types";
import { NotificationBellRow } from "./NotificationBellRow";

const TITLE = "Nightly report: 4 of 5 sources answered this month";
const SUMMARY = "Most used by Triage and Digest. The last source answers again tomorrow, or once an administrator raises its limit.";

function item(over: Partial<NotificationItem> = {}): NotificationItem {
  return {
    id: "n-1",
    kind: "notice",
    created_at: "2026-11-03T10:00:00Z",
    route: "/profile/quotas",
    title: TITLE,
    summary: SUMMARY,
    subtitle: "Reports",
    unread: true,
    ...over,
  } as NotificationItem;
}

function cutEverything() {
  vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockReturnValue(400);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(100);
}

async function nextFrame() {
  await act(async () => {
    await new Promise((resolve) => requestAnimationFrame(() => resolve(null)));
  });
}

const entry = () => screen.getByRole("button", { name: /Nightly report/ });

afterEach(() => vi.restoreAllMocks());

describe("NotificationBellRow", () => {
  it("reads a cut title and a cut summary whole when the entry takes the focus", async () => {
    cutEverything();
    renderWithProviders(<NotificationBellRow icon={null} item={item()} onOpen={() => {}} onMarkRead={() => {}} />);
    act(() => entry().focus());
    await nextFrame();
    const [tip] = await screen.findAllByRole("tooltip");
    expect(tip.textContent).toContain(TITLE);
    expect(tip.textContent).toContain(SUMMARY);
  });

  it("draws no tooltip when the texts fit", async () => {
    renderWithProviders(<NotificationBellRow icon={null} item={item()} onOpen={() => {}} onMarkRead={() => {}} />);
    act(() => entry().focus());
    await nextFrame();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("reads a summary longer than a tooltip to its last word in the row, by pointer and by keyboard", async () => {
    const user = userEvent.setup();
    const long = `${"The reminder lists every open point of the week. ".repeat(20)}Last word: harbour.`;
    const onOpen = vi.fn();
    renderWithProviders(<NotificationBellRow icon={null} item={item({ summary: long })} onOpen={onOpen} onMarkRead={() => {}} />);
    const more = screen.getByRole("button", { name: "Show more" });
    expect(entry().contains(more)).toBe(false);
    expect(more.getAttribute("aria-expanded")).toBe("false");

    await user.click(more);
    const less = screen.getByRole("button", { name: "Show less" });
    expect(document.getElementById(less.getAttribute("aria-controls") ?? "")?.textContent).toBe(long);
    await user.click(less);
    expect(screen.queryByRole("button", { name: "Show less" })).toBeNull();

    act(() => entry().focus());
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Show more" }));
    await user.keyboard("{Enter}");
    const again = screen.getByRole("button", { name: "Show less" });
    expect(document.getElementById(again.getAttribute("aria-controls") ?? "")?.textContent).toBe(long);
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Mark as read" }));
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("offers no Show more on a summary the tooltip holds whole", () => {
    cutEverything();
    renderWithProviders(<NotificationBellRow icon={null} item={item()} onOpen={() => {}} onMarkRead={() => {}} />);
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("opens from its button, and marks as read without opening", () => {
    const onOpen = vi.fn();
    const onMarkRead = vi.fn();
    renderWithProviders(<NotificationBellRow icon={null} item={item()} onOpen={onOpen} onMarkRead={onMarkRead} />);
    const markRead = screen.getByRole("button", { name: "Mark as read" });
    expect(entry().contains(markRead)).toBe(false);
    fireEvent.click(markRead);
    expect(onMarkRead).toHaveBeenCalledTimes(1);
    expect(onOpen).not.toHaveBeenCalled();
    fireEvent.click(entry());
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it("keeps the keyboard on the entry once Mark as read is gone", async () => {
    const user = userEvent.setup();
    function Row() {
      const [unread, setUnread] = useState(true);
      return <NotificationBellRow icon={null} item={item({ unread })} onOpen={() => {}} onMarkRead={() => setUnread(false)} />;
    }
    renderWithProviders(<Row />);
    act(() => screen.getByRole("button", { name: "Mark as read" }).focus());
    await user.keyboard("{Enter}");
    expect(screen.queryByRole("button", { name: "Mark as read" })).toBeNull();
    expect(document.activeElement).toBe(entry());
  });

  it("offers no Mark as read on an entry already read or a decision still waiting", () => {
    const { rerender } = renderWithProviders(
      <NotificationBellRow icon={null} item={item({ unread: false })} onOpen={() => {}} onMarkRead={() => {}} />,
    );
    expect(screen.queryByRole("button", { name: "Mark as read" })).toBeNull();
    rerender(
      <NotificationBellRow
        icon={null}
        item={item({ kind: "decision", source: "work_item", awaiting_answer: true })}
        onOpen={() => {}}
        onMarkRead={() => {}}
      />,
    );
    expect(screen.getByText("Action needed")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Mark as read" })).toBeNull();
  });
});
