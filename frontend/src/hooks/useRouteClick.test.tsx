/**
 * #4319: a whole row or card that opens a page behaves as a link. A plain click
 * navigates in the app; Ctrl, Cmd (meta), Shift and middle click open a new tab
 * and keep the list; a link inside the element keeps its own click.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { controlRouteClick, useRouteClick } from "@/hooks/useRouteClick";
import { endsTextSelection, opensInNewTab } from "@/lib/route-click";
import { renderWithProviders } from "@/testing/providers";

interface Row {
  id: string;
  name: string;
  status: string;
}

const ROWS: Row[] = [{ id: "a", name: "Alpha", status: "open" }];
const COLUMNS: DataTableColumn<Row>[] = [
  { key: "name", header: "Name", cell: (row) => row.name },
  { key: "status", header: "Status", cell: (row) => row.status },
];

afterEach(() => vi.restoreAllMocks());

describe("opensInNewTab", () => {
  const base = { button: 0, ctrlKey: false, metaKey: false, shiftKey: false };
  it("keeps a plain left click in the app", () => expect(opensInNewTab(base)).toBe(false));
  it("opens a new tab on Ctrl, Cmd, Shift and middle click", () => {
    expect(opensInNewTab({ ...base, ctrlKey: true })).toBe(true);
    expect(opensInNewTab({ ...base, metaKey: true })).toBe(true);
    expect(opensInNewTab({ ...base, shiftKey: true })).toBe(true);
    expect(opensInNewTab({ ...base, button: 1 })).toBe(true);
  });
  it("opens nothing when the click ends a text selection", () => {
    expect(endsTextSelection({ type: "Range", toString: () => "Alpha" })).toBe(true);
    expect(endsTextSelection({ type: "Caret", toString: () => "" })).toBe(false);
    expect(endsTextSelection(null)).toBe(false);
  });
});

function renderTable() {
  return renderWithProviders(
    <MemoryRouter initialEntries={["/list"]}>
      <Routes>
        <Route
          path="/list"
          element={<DataTable rows={ROWS} columns={COLUMNS} rowKey={(row) => row.id} emptyLabel="None." rowHref={(row) => `/cases/${row.id}`} rowTestId="routed-row" />}
        />
        <Route path="/cases/:id" element={<p>Case page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("a routed DataTable row (#4319)", () => {
  it("navigates in the app on a plain click on any cell", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderTable();
    fireEvent.click(screen.getByText("open"));
    expect(screen.getByText("Case page")).toBeTruthy();
    expect(open).not.toHaveBeenCalled();
  });

  it.each([
    ["Ctrl", { ctrlKey: true }],
    ["Cmd", { metaKey: true }],
    ["Shift", { shiftKey: true }],
  ])("opens a new tab on %s+click on a non-link cell and keeps the list", (_label, modifiers) => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderTable();
    fireEvent.click(screen.getByText("open"), modifiers);
    expect(open).toHaveBeenCalledWith("/cases/a", "_blank", "noopener");
    expect(screen.getAllByTestId("routed-row")).toHaveLength(1);
  });

  it("opens a new tab on a middle click", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderTable();
    fireEvent(screen.getByText("open"), new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    expect(open).toHaveBeenCalledWith("/cases/a", "_blank", "noopener");
    expect(screen.getAllByTestId("routed-row")).toHaveLength(1);
  });

  it("draws a real <a href> for the context menu", () => {
    renderTable();
    expect(screen.getByRole("link", { name: "Alpha" }).getAttribute("href")).toBe("/cases/a");
  });

  it("leaves a modified click on the link cell to the browser: the row opens nothing more", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderTable();
    fireEvent.click(screen.getByRole("link", { name: "Alpha" }), { ctrlKey: true });
    expect(open).not.toHaveBeenCalled();
  });
});

function Card({ href, onCopy = () => undefined }: { href: string; onCopy?: () => void }) {
  const routeClick = useRouteClick();
  const route = routeClick(href);
  return (
    <div data-testid="card" {...route}>
      <span>Body</span>
      <a href="/elsewhere">Inner link</a>
      <button type="button" {...controlRouteClick(route)}>
        Title
      </button>
      <button type="button" onClick={(event) => { event.stopPropagation(); onCopy(); }}>
        Copy
      </button>
      <button type="button" role="checkbox" aria-checked={false}>
        Select
      </button>
    </div>
  );
}

function renderCard(onCopy?: () => void) {
  return render(
    <MemoryRouter initialEntries={["/grid"]}>
      <Routes>
        <Route path="/grid" element={<Card href="/flows/1" onCopy={onCopy} />} />
        <Route path="/flows/:id" element={<p>Flow page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("useRouteClick on a card (#4319)", () => {
  it("navigates, opens a new tab on Ctrl+click, and lets an inner link keep its click", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    render(
      <MemoryRouter initialEntries={["/grid"]}>
        <Routes>
          <Route path="/grid" element={<Card href="/flows/1" />} />
          <Route path="/flows/:id" element={<p>Flow page</p>} />
        </Routes>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByText("Inner link"), { ctrlKey: true });
    expect(open).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("Body"), { metaKey: true });
    expect(open).toHaveBeenCalledWith("/flows/1", "_blank", "noopener");
    fireEvent.click(screen.getByText("Body"));
    expect(screen.getByText("Flow page")).toBeTruthy();
  });

  it.each([
    ["Ctrl", { ctrlKey: true }],
    ["Cmd", { metaKey: true }],
  ])("opens a new tab on %s+click on a title control that opens the row, and keeps the list", (_label, modifiers) => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderCard();
    fireEvent.click(screen.getByText("Title"), modifiers);
    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith("/flows/1", "_blank", "noopener");
    expect(screen.getByTestId("card")).toBeTruthy();
  });

  it("opens a new tab once on a middle click on the title control", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderCard();
    fireEvent(screen.getByText("Title"), new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    expect(open).toHaveBeenCalledTimes(1);
  });

  it("navigates in the app on a plain click on the title control", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    renderCard();
    fireEvent.click(screen.getByText("Title"));
    expect(screen.getByText("Flow page")).toBeTruthy();
  });

  it.each(["Copy", "Select"])("never opens the row on a middle click on the inner %s control", (name) => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderCard();
    fireEvent(screen.getByText(name), new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    expect(open).not.toHaveBeenCalled();
  });
});

describe("controlRouteClick without a route", () => {
  it("runs the fallback on a plain click and never opens a tab", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const fallback = vi.fn();
    render(
      <button type="button" {...controlRouteClick(undefined, fallback)}>
        Details
      </button>,
    );
    fireEvent.click(screen.getByText("Details"), { ctrlKey: true });
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(open).not.toHaveBeenCalled();
  });
});
