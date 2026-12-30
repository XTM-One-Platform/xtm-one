/**
 * A text link of the CTEM screens is the design system's `Link` - `yarn test`.
 *
 * Design system `Link` contract, RULE-01 and RULE-02: navigation written as
 * text uses `Link`, and its underline is never removed, at rest or on hover. A
 * bare router link reads as plain text until the pointer is on it. Write
 * `<Link asChild size="compact"><RouterLink to="...">...</RouterLink></Link>`,
 * as CaseRelevancePanel.tsx does.
 *
 *   1. `IN_APP_LINK_CLASS` only colours a visited design system `Link`: on a
 *      router link it draws neither the brand colour nor the underline.
 *   2. a router link that draws its own underline is one of the PENDING files,
 *      which predate this gate. The list only shrinks: migrate the file, then
 *      delete its entry.
 */
import { test } from "vitest";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative, sep } from "node:path";

// vitest runs from frontend/ (CI and `yarn test`), as no-class-name-assertions.test.ts.
const ROOT = join(process.cwd(), "src/pages/xtm-one/ctem");

const PENDING = [
  "AssetOverview.tsx",
  "AssetPrimaryAssetsSection.tsx",
  "CaseAcceptedRiskCard.tsx",
  "CaseAttackPath.tsx",
  "CaseEventDialog.tsx",
  "CaseWorkCard.tsx",
  "CasesAttentionBand.tsx",
  "CasesEmptyState.tsx",
  "CasesFreshness.tsx",
  "CasesKanban.tsx",
  "FleetActivityCard.tsx",
  "FleetTimelineCard.tsx",
  "LifecycleBandCard.tsx",
  "PrioritizationFunnel.tsx",
  "ValueBandCard.tsx",
  "case-ticket.tsx",
  "loop/AddSourceDialog.tsx",
  "loop/DestinationCardParts.tsx",
  "loop/SignalsDestinationsTab.tsx",
  "loop/SignalsOverviewTab.tsx",
  "loop/SignalsSummaryStrip.tsx",
];

/** The opening tags of the router's `Link` in a source, whatever name it is imported under. */
function routerLinkTags(source: string): string[] {
  const names = /import \{([^}]*)\} from "react-router-dom"/.exec(source)?.[1] ?? "";
  const name = /(?:^|[\s,])Link(?:\s+as\s+(\w+))?\s*(?:,|$)/.exec(names);
  if (!name) return [];
  return source.match(new RegExp(`<${name[1] ?? "Link"}\\b(?:=>|[^>])*>`, "g")) ?? [];
}

const drawsItsUnderline = (source: string) => routerLinkTags(source).some((tag) => /\bunderline\b/.test(tag));
const takesInAppClass = (source: string) => routerLinkTags(source).some((tag) => tag.includes("IN_APP_LINK_CLASS"));

const sources = readdirSync(ROOT, { recursive: true, encoding: "utf8" })
  .filter((file) => file.endsWith(".tsx") && !file.endsWith(".test.tsx"))
  .map((file) => ({
    path: relative(ROOT, join(ROOT, file)).split(sep).join("/"),
    text: readFileSync(join(ROOT, file), "utf8"),
  }));

test("the gate tells a bare router link from the design system's", () => {
  const bare = 'import { Link } from "react-router-dom";\n<Link to="/a" className={cn("hover:underline", IN_APP_LINK_CLASS)}>A</Link>';
  assert.ok(drawsItsUnderline(bare) && takesInAppClass(bare));
  const renamed = 'import { Link as RouterLink, useParams } from "react-router-dom";\n<RouterLink onClick={() => go()} className="underline">';
  assert.ok(drawsItsUnderline(renamed));
  const library =
    'import { Link as RouterLink } from "react-router-dom";\n<Link asChild className={IN_APP_LINK_CLASS}><RouterLink to="/a">A</RouterLink></Link>';
  assert.ok(!drawsItsUnderline(library) && !takesInAppClass(library));
});

test("IN_APP_LINK_CLASS is only passed to the design system's Link", () => {
  const offenders = sources.filter(({ text }) => takesInAppClass(text)).map(({ path }) => path);
  assert.deepEqual(offenders, [], `wrap the router link in the design system's Link: ${offenders.join(", ")}`);
});

test("no new CTEM file draws a text link with a bare router link", () => {
  const found = sources.filter(({ text }) => drawsItsUnderline(text)).map(({ path }) => path);
  assert.deepEqual(
    found.sort(),
    [...PENDING].sort(),
    "a new file uses the design system's Link; a migrated file leaves PENDING",
  );
});
