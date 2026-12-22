/**
 * The ⌘K entry of the XTM Hub registration card (#3596, #3603): the Filigran
 * Experience page, XTM One mode only. Run on the real manifests, through the
 * same `when` / `whenNot` filter the palette applies. `yarn test`.
 */
import { describe, expect, it } from "vitest";
import { matchCommands } from "./flatten";
import { resolveCommands } from "./registry";
import { CONTEXT_KEYS, type CommandContext } from "./types";
import { xtmHubRegistrationPath } from "../xtm-hub";

const IDS = ["experience.xtmHub"];

/** What the palette offers for the registration card, as `[id, navigate]`. */
function offered(context: Partial<CommandContext>): [string, string | undefined][] {
  const ctx = { route: "/", ...Object.fromEntries(CONTEXT_KEYS.map((key) => [key, false])), ...context } as CommandContext;
  return matchCommands(resolveCommands(ctx), "")
    .filter((command) => IDS.includes(command.id))
    .map((command) => [command.id, command.navigate]);
}

// `xtmHubRegistration` is the XTM One mode (CommandsProvider).
describe("the XTM Hub registration card in the command palette", () => {
  it("opens the Filigran Experience page, for an administrator", () => {
    expect(offered({ isAdmin: true, xtmHubRegistration: true })).toEqual([
      ["experience.xtmHub", "/filigran-experience#xtm-hub"],
    ]);
  });

  it("is an administrator's: nothing for anyone else", () => {
    expect(offered({ isAdmin: false, xtmHubRegistration: true })).toEqual([]);
  });

  it("does not exist in Copilot mode: no entry, so none points to the Filigran Experience page", () => {
    expect(offered({ isAdmin: true, xtmHubRegistration: false })).toEqual([]);
  });

  it("targets what the one helper says", () => {
    const [[, navigate]] = offered({ isAdmin: true, xtmHubRegistration: true });
    expect(navigate).toBe(xtmHubRegistrationPath({ xtmOne: true }));
  });
});
