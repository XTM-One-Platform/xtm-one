// SPDX-License-Identifier: Apache-2.0

/**
 * Filigran Experience (#3594): the license card and the XTM Hub registration
 * card of the page. Listed only while the cards exist (XTM One mode; `experiencePage`,
 * `xtmHubRegistration`); in Copilot mode the license is found through
 * `settings.parameters`. The XTM Hub path is `xtmHubRegistrationPath()`'s: a
 * manifest cannot call it, so `lib/commands/xtm-hub-commands.test.ts` pins it.
 */
import { defineCommands } from "@/lib/commands/types";

export default defineCommands([
  {
    id: "experience.license",
    category: "Filigran Experience",
    title: "Enterprise License",
    keywords: ["licence", "edition"],
    when: ["isAdmin", "experiencePage"],
    navigate: "/filigran-experience",
  },
  {
    id: "experience.xtmHub",
    category: "Filigran Experience",
    title: "XTM Hub",
    keywords: ["register", "registration", "connect"],
    when: ["isAdmin", "xtmHubRegistration"],
    navigate: "/filigran-experience#xtm-hub",
  },
]);
