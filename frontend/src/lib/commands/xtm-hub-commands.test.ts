/**
 * The ⌘K entry of the XTM Hub registration card (#3596): the Filigran Experience
 * page while its flag is on, Settings > Platform otherwise, XTM One mode only.
 * Run on the real manifests, through the same `when` / `whenNot` filter the
 * palette applies. `yarn test`.
 */
import { describe, expect, it } from "vitest";
import { matchCommands } from "./flatten";
import { resolveCommands } from "./registry";
import { CONTEXT_KEYS, type CommandContext } from "./types";
import { xtmHubRegistrationPath } from "../xtm-hub";

const IDS = ["settings.xtmHub", "filigranExperience.xtmHub"];

/** What the palette offers for the registration card, as `[id, navigate]`. */
function offered(context: Partial<CommandContext>): [string, string | undefined][] {
  const ctx = { route: "/", ...Object.fromEntries(CONTEXT_KEYS.map((key) => [key, false])), ...context } as CommandContext;
  return matchCommands(resolveCommands(ctx), "")
    .filter((command) => IDS.includes(command.id))
    .map((command) => [command.id, command.navigate]);
}

// `xtmHubRegistration` is the XTM One mode; `filigranExperience` the page's flag AND that mode (CommandsProvider).
describe("the XTM Hub registration card in the command palette", () => {
  it("opens the Filigran Experience page with the flag on, for an administrator", () => {
    expect(offered({ isAdmin: true, xtmHubRegistration: true, filigranExperience: true })).toEqual([
      ["filigranExperience.xtmHub", "/filigran-experience#xtm-hub"],
    ]);
  });

  it("opens Settings > Platform with the flag off, for an administrator", () => {
    expect(offered({ isAdmin: true, xtmHubRegistration: true, filigranExperience: false })).toEqual([
      ["settings.xtmHub", "/settings/platform#xtm-hub"],
    ]);
  });

  it("is an administrator's: nothing for anyone else, the flag on or off", () => {
    expect(offered({ isAdmin: false, xtmHubRegistration: true, filigranExperience: true })).toEqual([]);
    expect(offered({ isAdmin: false, xtmHubRegistration: true, filigranExperience: false })).toEqual([]);
  });

  it("does not exist in Copilot mode: no entry, so none points to the Filigran Experience page", () => {
    expect(offered({ isAdmin: true, xtmHubRegistration: false, filigranExperience: false })).toEqual([]);
  });

  it("targets what the one helper says", () => {
    for (const filigranExperience of [true, false]) {
      const [[, navigate]] = offered({ isAdmin: true, xtmHubRegistration: true, filigranExperience });
      expect(navigate).toBe(xtmHubRegistrationPath({ xtmOne: true, filigranExperience }));
    }
  });
});
