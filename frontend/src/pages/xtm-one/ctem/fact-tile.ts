// SPDX-License-Identifier: Apache-2.0

/**
 * The one CTEM figure tile (#5284, scope addition 1): the design-system tile radius
 * (`rounded-sm`, 4 px, dev-docs/reference/frontend-design-system.md), a soft edge and the
 * default elevation. The case fact tiles (CaseAttentionNow), the signal source Destinations
 * chips (SignalSourcePage) and the destination StatTile (DestinationCardParts) all draw it,
 * so the three cannot drift apart again; `fact-tile.test.ts` keeps hand-made tiles off
 * `rounded-md` and wider.
 */
export const FACT_TILE_CLASS = "rounded-sm border border-elevation-subtle-soft bg-elevation-default";
