// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM figure tiles on the design-system tile radius (#5284, scope addition 1) - `yarn test`.
 *
 * A bordered, padded box drawn by hand under pages/xtm-one/ctem is a tile or a chip: it takes
 * `rounded-sm` (4 px), best through FACT_TILE_CLASS, never `rounded-md` (12 px) or wider. The
 * second report of a hand-made tile on `rounded-md` (StatTile of the Destinations tab) made this
 * a gate, next to chip-radius.test.ts for pills. A container that is not a tile (an option card
 * of a dialog, a list frame) is named below with its reason; never add a KPI tile there.
 */
import { expect, test } from "vitest";
import { readdirSync, readFileSync } from "node:fs";
import { join, sep } from "node:path";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { CLICKABLE_FACT_TILE_CLASS, FACT_TILE_CLASS } from "./fact-tile";

// vitest runs from frontend/ (CI and `yarn test`), as chip-radius.test.ts.
const CTEM = join(process.cwd(), "src", "pages", "xtm-one", "ctem") + sep;

const CLASS_STRING = /["'`]([^"'`\n]*)["'`]/g;

/** Containers, not tiles: kept on rounded-md, each with its reason (#5284 sweep). */
const CONTAINERS: Record<string, number> = {
  // The provider option cards of the Add source dialog: a clickable card of a picker, not a figure.
  "loop/AddSourceDialog.tsx": 1,
  // The failed-bundle list of a destination is an unpadded list frame: not matched.
};

/** A hand-made tile: a 1 px edge, an inline padding and a radius wider than the DS tile. */
function isWideTile(classes: string): boolean {
  // rounded-md is the only wider radius of the migrated scale (count-legacy fails any other).
  if (!/(?:^|\s)rounded-md(?=\s|$)/.test(classes)) return false;
  if (!/(?:^|\s)border(?=\s|$)/.test(classes)) return false;
  return /(?:^|\s)(?:p|px|py)-[\d.]+(?=\s|$)/.test(classes);
}

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(path);
    return /\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

test("the shared CTEM tile is the design-system tile", () => {
  expect(FACT_TILE_CLASS).toMatch(/(?:^|\s)rounded-sm(?=\s|$)/);
  expect(FACT_TILE_CLASS).toMatch(/(?:^|\s)border(?=\s|$)/);
  expect(isWideTile(`${FACT_TILE_CLASS} px-3 py-2`)).toBe(false);
});

test("a clickable fact tile is the tile with the one button-role focus ring (#5355 UX round 4)", () => {
  expect(CLICKABLE_FACT_TILE_CLASS).toContain(FACT_TILE_CLASS);
  expect(CLICKABLE_FACT_TILE_CLASS).toContain(BUTTON_ROLE_FOCUS_RING);
  // The case Relevance and Exposure tiles sit in one row: both draw the shared class, never a
  // ring by hand, so Tab from one to the other keeps one ring style.
  for (const file of ["CaseAttentionNow.tsx", "CaseExposureRead.tsx"]) {
    const source = readFileSync(join(CTEM, file), "utf8");
    expect(source, file).toContain("CLICKABLE_FACT_TILE_CLASS");
    expect(source, file).not.toMatch(/focus-visible:ring-2/);
  }
});

test("no hand-made CTEM tile is drawn on rounded-md", () => {
  const counts: Record<string, number> = {};
  for (const path of sourceFiles(CTEM)) {
    const hits = [...readFileSync(path, "utf8").matchAll(CLASS_STRING)].filter((m) => isWideTile(m[1])).length;
    if (hits > 0) counts[path.slice(CTEM.length).split(sep).join("/")] = hits;
  }
  expect(counts).toEqual(CONTAINERS);
});

test("the wide-tile pattern catches tiles and leaves round shapes and DS tiles alone", () => {
  for (const tile of [
    "flex min-w-0 flex-col gap-1 rounded-md border border-elevation-subtle px-2.5 py-2",
    "rounded-md border py-1 text-left",
  ]) {
    expect(isWideTile(tile), tile).toBe(true);
  }
  for (const other of [
    "flex min-w-0 flex-col gap-1 rounded-sm border border-elevation-subtle-soft px-2.5 py-2",
    "h-8 w-8 rounded-full border border-elevation-subtle",
    "rounded-md bg-elevation-hover px-2",
  ]) {
    expect(isWideTile(other), other).toBe(false);
  }
});
