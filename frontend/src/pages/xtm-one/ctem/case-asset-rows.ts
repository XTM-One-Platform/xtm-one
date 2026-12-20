// SPDX-License-Identifier: Apache-2.0

/**
 * The pure half of the case page's asset card (#6307): the per-source state words, the worst state of a row across its
 * sources, and the rows shown with or without the assets no affected product runs on.
 */
import type { CtemCaseAssetRow, CtemCaseAssetSourceState, CtemCaseAssetTable } from "@/hooks/api/useCtemCasesApi";

/** The per-source states as their chip names them, Open first. @i18n-keys */
export const SOURCE_STATE_LABEL = {
  open: "Open (finding)",
  fixed: "Fixed (finding)",
  unread: "Not read (source state)",
} as const satisfies Record<CtemCaseAssetSourceState, string>;

/** Open first, then a source that could not be read, then Fixed. */
export const SOURCE_STATE_RANK: Record<CtemCaseAssetSourceState, number> = { open: 0, unread: 1, fixed: 2 };

/** The worst state of a row across its sources: Open wins, then Not read, then Fixed; null with no source. */
export function rowState(row: CtemCaseAssetRow): CtemCaseAssetSourceState | null {
  let worst: CtemCaseAssetSourceState | null = null;
  for (const s of row.sources) if (worst === null || SOURCE_STATE_RANK[s.state] < SOURCE_STATE_RANK[worst]) worst = s.state;
  return worst;
}

/** The rows shown: every affected asset, plus the ones no affected product runs on when the switch is on. */
export function shownAssetRows(table: CtemCaseAssetTable, showNotAffected: boolean): CtemCaseAssetRow[] {
  return showNotAffected ? table.rows : table.rows.filter((r) => r.affected);
}
