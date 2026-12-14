// SPDX-License-Identifier: Apache-2.0

import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";

/**
 * The one CTEM figure tile (#5284, scope addition 1): the design-system tile radius
 * (`rounded-sm`, 4 px, dev-docs/reference/frontend-design-system.md), a soft edge and the
 * default elevation. The case fact tiles (CaseAttentionNow), the signal source Destinations
 * chips (SignalSourcePage) and the destination StatTile (DestinationCardParts) all draw it,
 * so the three cannot drift apart again; `fact-tile.test.ts` keeps hand-made tiles off
 * `rounded-md` and wider.
 */
export const FACT_TILE_CLASS = "rounded-sm border border-elevation-subtle-soft bg-elevation-default";

/**
 * A fact tile that opens something (the case Relevance and Exposure tiles, #5355): the tile,
 * its padding, the hover and the one focus ring of `BUTTON_ROLE_FOCUS_RING`, so Tab moving
 * from one clickable tile to the next keeps one ring style. Never add a ring by hand next to it.
 */
export const CLICKABLE_FACT_TILE_CLASS = [
  "flex min-w-0 items-center gap-2 px-3 py-2 text-left transition-colors hover:bg-elevation-hover",
  FACT_TILE_CLASS,
  BUTTON_ROLE_FOCUS_RING,
].join(" ");
