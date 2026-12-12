// SPDX-License-Identifier: Apache-2.0

/** The pure half of `ExposureFindingsTable` (#5213): which of its columns a page shows. */
import type { ExposureFindingRow } from "@/hooks/api/useCtemSignalsApi";

/** Columns a page may leave out when every row of it is empty there (the identity columns never are). */
const EMPTY_PRONE: Record<string, (f: ExposureFindingRow) => unknown> = {
  trigger_path: (f) => f.trigger_path,
  severity: (f) => f.severity,
  case: (f) => f.case,
};

/** The columns the page shows: the empty-prone ones dropped when no row of the page fills them. */
export function nonEmptyColumns<T extends { key: string }>(columns: T[], rows: readonly ExposureFindingRow[]): T[] {
  if (rows.length === 0) return columns;
  return columns.filter((c) => !(c.key in EMPTY_PRONE) || rows.some((r) => !!EMPTY_PRONE[c.key](r)));
}
