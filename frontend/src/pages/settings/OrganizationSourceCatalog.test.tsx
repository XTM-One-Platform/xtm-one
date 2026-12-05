// The source step of the sync setup dialog as a catalog (#3942): search by name or category, sources grouped by
// category, the readable ones first, the not connected ones collapsed with a link, keyboard as a radio group.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import type { ImportSourceKey } from "@/hooks/api/useOrganizationContextApi";
import { IMPORT_SOURCE_CATEGORY, IMPORT_SOURCE_NAMES, importSourceCategory, importSourceMatches } from "@/lib/organization-profile";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import { OrganizationSourceCatalog, type CatalogSourceEntry } from "./OrganizationSourceCatalog";

/** 10 real sources plus 18 more of every kind: the catalog at the size the inventory roadmap brings (25+). */
const REAL: CatalogSourceEntry[] = Object.keys(IMPORT_SOURCE_NAMES).map((source, i) => ({
  source: source as ImportSourceKey,
  available: i % 3 !== 1,
  reason: "",
  reason_code: i % 3 === 1 ? "not_connected" : undefined,
}));
const EXTRA = Array.from({ length: 18 }, (_, i) => `fixture${String(i).padStart(2, "0")}`);
const FIXTURE: CatalogSourceEntry[] = [
  ...REAL,
  ...EXTRA.map((source, i) => ({ source: source as ImportSourceKey, available: i % 2 === 0, reason: "", reason_code: i % 2 === 0 ? undefined : "not_connected" })),
];

const choiceId = (key: string) => `org-import-choice-${key}`;

function renderCatalog(overrides: Partial<Parameters<typeof OrganizationSourceCatalog>[0]> = {}) {
  const onSelect = vi.fn();
  const onClear = vi.fn();
  const onConfirm = vi.fn();
  renderWithProviders(
    <MemoryRouter>
      <OrganizationSourceCatalog
        entries={FIXTURE}
        selected={null}
        onSelect={onSelect}
        onClear={onClear}
        onConfirm={onConfirm}
        outbound={false}
        choiceId={choiceId}
        label="Source"
        {...overrides}
      />
    </MemoryRouter>,
  );
  return { onSelect, onClear, onConfirm };
}

describe("import source categories (#3942)", () => {
  it("declares a category for every source the dialog names, so a new source lands in its group", () => {
    for (const source of Object.keys(IMPORT_SOURCE_NAMES)) {
      expect(IMPORT_SOURCE_CATEGORY[source], `${source} has no category in IMPORT_SOURCE_CATEGORY`).toBeTruthy();
    }
    expect(importSourceCategory("crowdstrike")).toBe("endpoint");
    expect(importSourceCategory("unknown-source")).toBe("other");
  });

  it("matches a source by its name, its key or its category's words", () => {
    expect(importSourceMatches("crowdstrike", "falcon", "Endpoint, EDR and MDM")).toBe(true);
    expect(importSourceMatches("crowdstrike", "edr", "Endpoint, EDR and MDM")).toBe(true);
    expect(importSourceMatches("servicenow", "cmdb", "CMDB and IT asset management")).toBe(true);
    expect(importSourceMatches("github", "cmdb", "Code")).toBe(false);
    expect(importSourceMatches("github", "", "Code")).toBe(true);
  });
});

describe("OrganizationSourceCatalog (#3942)", () => {
  it("shows the readable sources grouped by category, and the others collapsed under Not connected (N)", () => {
    renderCatalog();
    const readable = screen.getByRole("radiogroup", { name: "Source" });
    const readableCount = FIXTURE.filter((entry) => entry.available).length;
    expect(within(readable).getAllByRole("radio")).toHaveLength(readableCount);
    expect(within(readable).getByRole("heading", { name: "Filigran platforms" })).toBeTruthy();
    expect(within(readable).getByRole("heading", { name: "Endpoint, EDR and MDM" })).toBeTruthy();
    const unreadable = FIXTURE.length - readableCount;
    const toggle = screen.getByRole("button", { name: `Not connected (${unreadable})` });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(screen.getAllByRole("link", { name: "Connect" })).toHaveLength(unreadable);
  });

  it("finds a platform by name and by category, and says when nothing matches", () => {
    renderCatalog();
    const search = screen.getByRole("searchbox", { name: "Search platforms by name or category" });
    expect(document.activeElement).toBe(search);
    fireEvent.change(search, { target: { value: "edr" } });
    const readable = screen.getByRole("radiogroup", { name: "Source" });
    for (const radio of within(readable).getAllByRole("radio")) {
      expect(importSourceCategory(radio.id.replace("org-import-choice-", ""))).toBe("endpoint");
    }
    fireEvent.change(search, { target: { value: "zzz-nothing" } });
    expect(screen.getByTestId("org-import.no-match").textContent).toContain("No platform matches");
  });

  it("filters on Connected and Not connected", () => {
    renderCatalog();
    fireEvent.click(screen.getByRole("radio", { name: "Not connected" }));
    expect(screen.queryByRole("radiogroup", { name: "Source" })).toBeNull();
    expect(screen.getByRole("button", { name: /Not connected \(\d+\)/ }).getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(screen.getByRole("radio", { name: "Connected" }));
    expect(screen.queryByTestId("org-import.not-connected")).toBeNull();
  });

  it("moves the choice with the arrow keys over readable tiles only, and Enter picks and goes next", () => {
    const { onSelect, onConfirm } = renderCatalog({ selected: "opencti" });
    const readable = screen.getByRole("radiogroup", { name: "Source" });
    const radios = within(readable).getAllByRole("radio");
    const at = radios.findIndex((radio) => radio.id === choiceId("opencti"));
    fireEvent.keyDown(radios[at], { key: "ArrowRight" });
    const next = radios[(at + 1) % radios.length].id.replace("org-import-choice-", "");
    expect(onSelect).toHaveBeenCalledWith(next);
    fireEvent.keyDown(radios[at], { key: "Enter" });
    expect(onConfirm).toHaveBeenCalledWith("opencti");
  });

  it("clears a choice the search or a filter hides, and keeps one still shown (UX round 1, B2)", () => {
    const { onClear } = renderCatalog({ selected: "opencti" });
    const search = screen.getByRole("searchbox", { name: "Search platforms by name or category" });
    fireEvent.change(search, { target: { value: "opencti" } });
    expect(onClear).not.toHaveBeenCalled();
    fireEvent.change(search, { target: { value: "edr" } });
    expect(onClear).toHaveBeenCalled();
  });

  it("goes next on Enter in the search when exactly one readable platform matches", () => {
    const { onConfirm } = renderCatalog();
    const search = screen.getByRole("searchbox", { name: "Search platforms by name or category" });
    fireEvent.change(search, { target: { value: "OpenCTI" } });
    fireEvent.keyDown(search, { key: "Enter" });
    expect(onConfirm).toHaveBeenCalledWith("opencti");
  });
});
