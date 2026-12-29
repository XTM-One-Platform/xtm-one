// SPDX-License-Identifier: Apache-2.0

/**
 * The columns the Cases list draws by default on a 1728 px screen (UX round 1 on #7242, B1). The table must
 * not scroll sideways there in any language, and French and Spanish are the widest. jsdom has no layout, so
 * the set is pinned: a column added to it is measured in the lab in en, fr, es and ja, on a list of mixed
 * priorities, statuses and long owner names, before this list changes.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { CASE_PRIORITY_LABEL } from "./cases-shared";

const SOURCE = readFileSync(join(process.cwd(), "src/pages/xtm-one/CtemCases.tsx"), "utf8");
const DEFINITIONS = SOURCE.slice(SOURCE.indexOf("const columns: DataTableColumn"), SOURCE.indexOf("\n  ];\n"));

/** Each column's key with its own source, in order. */
const columns = DEFINITIONS.split(/\n {4}\{\n/)
  .slice(1)
  .map((text) => ({ key: /^\s{6}key: "(\w+)"/m.exec(text)?.[1], text }));

describe("the Cases list at 1728 (#7226)", () => {
  it("draws by default only the columns measured to fit in every language", () => {
    const shown = columns
      .filter(({ text }) => !/defaultHidden: true/.test(text) && !/hideBelow: "9xl"/.test(text))
      .map(({ key }) => key);
    expect(shown).toEqual(["priority", "fix", "primary_assets", "owner", "due", "last_change", "state", "waits_on"]);
  });

  it("lets the columns that step aside come back from the Columns picker", () => {
    const aside = columns.filter(({ text }) => /hideBelow: "9xl"/.test(text));
    expect(aside.map(({ key }) => key)).toEqual(["kev", "assets", "created"]);
    expect(aside.every(({ text }) => /hideable: true/.test(text))).toBe(true);
  });

  it("names a medium priority as a priority, never as a time horizon", () => {
    const key = CASE_PRIORITY_LABEL.medium as keyof typeof en;
    expect([en[key], fr[key], es[key], ja[key]]).toEqual(["Medium", "Moyenne", "Media", "中"]);
  });
});
