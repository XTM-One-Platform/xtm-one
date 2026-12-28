// SPDX-License-Identifier: Apache-2.0

/**
 * Every card title of Profile > MCP Endpoint has one size: the cards of the tab
 * live in two files, and `content-base` (14 px) beside `text-base` (16 px) read
 * as two levels of heading.
 */
import { expect, test } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const read = (file: string) => readFileSync(join(process.cwd(), "src/pages", file), "utf8");

/** The class strings of the `CardTitle`s in a source, their words sorted. */
const titleClasses = (source: string) =>
  [...source.matchAll(/<CardTitle\b[^>]*?className="([^"]*)"/g)].map(([, classes]) => classes.split(/\s+/).sort().join(" "));

test("the cards of the MCP Endpoint tab share one title style", () => {
  const profile = read("Profile.tsx");
  const tab = titleClasses(profile.slice(profile.indexOf("function MCPEndpointProfileSection()")));
  const applications = titleClasses(read("profile/AuthorizedApplicationsCard.tsx"));
  expect(tab.length).toBeGreaterThan(1);
  expect(applications).toHaveLength(1);
  expect(new Set([...tab, ...applications])).toEqual(new Set(["flex gap-2 items-center text-base"]));
});
