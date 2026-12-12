// The artifact switcher trigger lets its name shrink (#5194, UX round 2 self-check:
// at 1080 the library Button's inner span kept the 372 px file name inside a
// 124 px trigger, so the name ran across Edit and Copy). jsdom does not lay out,
// so the guard reads the class the trigger carries; the lab render measures it.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

const source = readFileSync(resolve(__dirname, "ArtifactPanel.tsx"), "utf8");

describe("artifact switcher trigger", () => {
  it("lets the Button's inner span shrink so the name truncates", () => {
    const start = source.indexOf('label={t_i18n("Switch artifact")}');
    expect(start).toBeGreaterThan(-1);
    const trigger = source.slice(start, source.indexOf("/>", start));
    expect(trigger).toContain("[&>span]:min-w-0");
    expect(trigger).toContain("[&>span]:max-w-full");
    expect(trigger).toContain("TruncatedText");
  });
});
