// SPDX-License-Identifier: Apache-2.0

/**
 * Filigran Experience (#3594): the XTM Hub registration card of the page.
 * Listed only while the card exists (`xtmHubRegistration`: XTM One mode). The
 * path is `xtmHubRegistrationPath()`'s: a manifest cannot call it, so
 * `lib/commands/xtm-hub-commands.test.ts` pins it.
 */
import { defineCommands } from "@/lib/commands/types";

export default defineCommands([
  {
    id: "experience.xtmHub",
    category: "Filigran Experience",
    title: "XTM Hub",
    keywords: ["register", "registration", "connect"],
    when: ["isAdmin", "xtmHubRegistration"],
    navigate: "/filigran-experience#xtm-hub",
  },
]);
