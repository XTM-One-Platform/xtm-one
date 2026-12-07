// SPDX-License-Identifier: Apache-2.0
// A capability-gated create action is hidden on every surface that offers it (#4093, UX round 1
// of #4105, B3): each page that navigates to /agents/new reads useCapability("agents.create").
// The server refuses the creation anyway; this keeps the UI from offering a dead end.
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative, resolve } from "node:path";
import { describe, expect, it } from "vitest";

const SRC = resolve(__dirname, "..");

/* Where /agents/new is the destination of a create action, not a back link or the route. */
const NOT_A_CREATE_ACTION = new Set([
  "App.tsx",
  "pages/NewAgent.tsx",
  "pages/NewAgentImport.tsx",
  "pages/NewAgentWizard.tsx",
]);

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    return name.endsWith(".tsx") && !name.includes(".test.") ? [path] : [];
  });
}

describe("agent create actions follow agents.create", () => {
  const offering = sources(SRC)
    .map((path) => ({ file: relative(SRC, path).split("\\").join("/"), text: readFileSync(path, "utf8") }))
    .filter(({ file, text }) => text.includes('"/agents/new"') && !NOT_A_CREATE_ACTION.has(file));

  it("finds the surfaces it guards", () => {
    expect(offering.map((s) => s.file)).toEqual(expect.arrayContaining(["pages/AgentsHub.tsx", "pages/AgentStudio.tsx", "pages/Dashboard.tsx"]));
  });

  it.each(offering.map((s) => [s.file, s.text]))("%s reads the agents.create capability", (_file, text) => {
    expect(text).toContain('useCapability("agents.create")');
  });
});
