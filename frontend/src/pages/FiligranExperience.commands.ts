// SPDX-License-Identifier: Apache-2.0

/**
 * Filigran Experience (#3594): the XTM Hub registration card, once the page
 * takes it over from Settings > Platform (#3596). Listed only while the page
 * is (`filigranExperience`: XTM One mode with its flag on).
 */
import { defineCommands } from "@/lib/commands/types";

export default defineCommands([
  {
    id: "filigranExperience.xtmHub",
    category: "Filigran Experience",
    title: "XTM Hub",
    keywords: ["register", "registration", "connect"],
    when: ["isAdmin", "filigranExperience"],
    navigate: "/filigran-experience#xtm-hub",
  },
]);
