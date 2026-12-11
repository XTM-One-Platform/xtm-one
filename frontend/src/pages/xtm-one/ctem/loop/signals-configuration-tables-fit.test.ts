// The Configuration tables fit their box at 1080 in every language (#4686 reopened, UX lab retest 831c5083 on main
// 22a918ee: the Paths tab drew 893 px in an 844 px box in fr, 888 in es, 869 in ja; the Sources tab 871 in 850 in fr).
// Under the auto table layout a cell's min-content width sets its column, and a nowrap ellipsis label counts whole:
// the fill column grew to its longest label. The fill cells carry max-w-0 beside w-full, so the column takes exactly
// the width the other columns leave, and the name wrappers carry no fixed minimum.
// jsdom draws no layout: the source is the contract here, the lab render at 1080 the proof.

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const read = (path: string) => readFileSync(join(process.cwd(), path), "utf8");

/** The text of one column object of a table, from its key (the one followed by its header) to the next column. */
function column(source: string, key: string, header: string): string {
  const start = source.search(new RegExp(`key: "${key}",\\s*header: "${header}"`));
  expect(start, `column ${key}`).toBeGreaterThan(-1);
  const next = source.indexOf("key: ", start + 5);
  return source.slice(start, next === -1 ? undefined : next);
}

describe("signals configuration tables fit their box", () => {
  it("gives the DataTable fill column no min-content floor", () => {
    const table = read("src/components/ui/data-table.tsx");
    expect(table).toContain('role === "fill" ? "w-full max-w-0"');
  });

  it("lets the Paths tab name shrink inside its fill cell", () => {
    const path = column(read("src/pages/xtm-one/ctem/loop/SignalPathsTab.tsx"), "path", "Trigger path");
    expect(path).toContain("fill: true");
    expect(path).toContain('<span className="block min-w-0 flex-1">');
  });

  it("lets the Sources tab name shrink inside its fill cell, with no fixed minimum", () => {
    const name = column(read("src/pages/xtm-one/ctem/loop/SignalsConfiguration.tsx"), "name", "Source");
    expect(name).toContain("fill: true");
    expect(name).not.toContain("min-w-[10rem]");
    expect(name).toContain('<span className="block min-w-0 flex-1">');
  });
});
