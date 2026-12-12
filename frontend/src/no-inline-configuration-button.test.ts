/**
 * One header "Configuration" button - `yarn test` (#5131, UX r1 B4 on #5142).
 *
 * CTEM > Cases, Inventory and Signals open their configuration page from the same secondary button top right,
 * `PageConfigurationButton` (components/ui/page-configuration-button.tsx). No page under src/pages draws its own
 * copy (the settings icon followed by the "Configuration" label), and the three pages call the component.
 */
import { test } from "vitest";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative, sep } from "node:path";

// vitest runs from frontend/ (CI and `yarn test`), as no-hand-rolled-menu.test.ts.
const SRC = join(process.cwd(), "src");
const PAGES = join(SRC, "pages");

function* sourceFiles(dir: string): Generator<string> {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) yield* sourceFiles(full);
    else if (/\.tsx$/.test(entry.name) && !/\.test\.tsx$/.test(entry.name)) yield full;
  }
}

const INLINE_COPY = /<Icon\s+name="settings"[^>]*\/>\s*\{t_i18n\("Configuration"\)\}/;

test("no page draws its own header Configuration button", () => {
  const offenders: string[] = [];
  for (const file of sourceFiles(PAGES)) {
    if (INLINE_COPY.test(readFileSync(file, "utf8"))) offenders.push(relative(SRC, file).split(sep).join("/"));
  }
  assert.deepEqual(offenders, [], `inline Configuration button in: ${offenders.join(", ")}`);
});

test("Cases, Inventory and Signals use the shared PageConfigurationButton", () => {
  for (const page of ["CtemCases.tsx", "CtemInventory.tsx", "CtemSignals.tsx"]) {
    assert.match(readFileSync(join(PAGES, "xtm-one", page), "utf8"), /<PageConfigurationButton\b/, page);
  }
});
