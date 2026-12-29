// SPDX-License-Identifier: Apache-2.0

/** The Assets column of the cases list (#7240): how many devices are still open, of the devices of the case. */
import { isOpenCaseState, type CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";

type Counts = Pick<CtemCaseSummary, "state" | "remediation_kind" | "asset_count" | "asset_count_source" | "open_asset_count">;

/** The kinds a version closes: their devices are read from the versions they run, never from their issues. */
const VERSION_KINDS: ReadonlySet<string> = new Set(["patch", "upgrade"]);

/**
 * The devices still open on an open case that closes them one by one, null on any other row. The server sorts by the
 * same rule (`ctem_cases_list_query.assets_shown`).
 */
export function openCaseAssets(c: Counts): number | null {
  if (!isOpenCaseState(c.state) || VERSION_KINDS.has(c.remediation_kind) || c.asset_count_source !== "issues") return null;
  return c.open_asset_count ?? null;
}

/** What the column sorts by: the open devices, else the devices of the case. */
export function caseAssetsSort(c: Counts): number | null {
  return openCaseAssets(c) ?? c.asset_count;
}

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** The cell: "2 of 29" once the case closed some devices, else its one count. */
export function caseAssetsCell(c: Counts, t_i18n: Translate, format: (n: number | null) => string): string {
  const open = openCaseAssets(c);
  return open === null || open === c.asset_count ? format(c.asset_count) : t_i18n("{shown} of {total}", { shown: format(open), total: format(c.asset_count) });
}
