/**
 * Where the ⌘K search for the license leads (#3603): the Filigran Experience
 * page in XTM One mode, Settings > Platform in Copilot mode - the page that
 * holds the license card in each. Run on the real manifests, through the same
 * `when` / `whenNot` filter the palette applies. `yarn test`.
 */
import { describe, expect, it } from "vitest";
import { matchCommands } from "./flatten";
import { resolveCommands } from "./registry";
import { CONTEXT_KEYS, type CommandContext } from "./types";

/** What the palette lists for `needle`, as `[id, navigate]`. */
function found(needle: string, context: Partial<CommandContext>): [string, string | undefined][] {
  const ctx = { route: "/", ...Object.fromEntries(CONTEXT_KEYS.map((key) => [key, false])), ...context } as CommandContext;
  return matchCommands(resolveCommands(ctx), needle).map((command) => [command.id, command.navigate]);
}

// `experiencePage` is the XTM One mode (CommandsProvider).
describe("the license in the command palette", () => {
  it.each(["licence", "license"])("XTM One mode: %s finds the Filigran Experience page only", (needle) => {
    expect(found(needle, { isAdmin: true, experiencePage: true })).toEqual([["experience.license", "/filigran-experience"]]);
  });

  it("Copilot mode: licence finds Settings > Platform only", () => {
    expect(found("licence", { isAdmin: true, experiencePage: false })).toEqual([["settings.parameters", "/settings/platform"]]);
  });

  it("is an administrator's: nothing for anyone else", () => {
    expect(found("licence", { isAdmin: false, experiencePage: true })).toEqual([]);
    expect(found("licence", { isAdmin: false, experiencePage: false })).toEqual([]);
  });

  it("Settings > Platform is offered once in each mode", () => {
    for (const experiencePage of [true, false]) {
      const platform = found("", { isAdmin: true, experiencePage }).filter(([, navigate]) => navigate === "/settings/platform");
      expect(platform).toHaveLength(1);
    }
  });
});
