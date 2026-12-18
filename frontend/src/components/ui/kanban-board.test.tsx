// KanbanBoard column counts read compact from 1,000, like the toolbar total (UX r2 B1 on #6147):
// the exact value stays on hover and in the accessible name.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { KanbanBoard } from "./kanban-board";

const COLUMNS = [
  { key: "resolved", label: "Resolved", items: ["a"], total: 1260 },
  { key: "new", label: "New", items: ["b", "c"], total: 10 },
];

function board() {
  return (
    <KanbanBoard
      columns={COLUMNS}
      getId={(i) => i}
      renderCard={(i) => <span>{i}</span>}
      emptyLabel="No case"
      testId="board"
      cardTestId="card"
    />
  );
}

describe("KanbanBoard column count", () => {
  it("draws a count of 1,000 or more compact, the exact value on hover and for screen readers", () => {
    renderWithProviders(board());
    const count = screen.getByTestId("board-resolved-count");
    expect(count.textContent).toBe("1.3K");
    expect(count.getAttribute("title")).toBe("1,260");
    expect(screen.getByText("1,260")).toBeTruthy();
  });

  it("keeps the screen-reader count in one box with the figure, so it never widens the page (UX r3 B1 on #6147)", () => {
    renderWithProviders(board());
    const sr = screen.getByText("1,260");
    const figure = screen.getByTestId("board-resolved-count");
    expect(figure.getAttribute("aria-hidden")).toBe("true");
    expect(sr.parentElement).toBe(figure.parentElement);
    expect(figure.nextElementSibling).toBe(sr);
  });

  it("draws a count under 1,000 as is, with no tooltip", () => {
    renderWithProviders(board());
    const count = screen.getByTestId("board-new-count");
    expect(count.textContent).toBe("10");
    expect(count.getAttribute("title")).toBeNull();
  });
});
