// SPDX-License-Identifier: Apache-2.0

/**
 * The pure half of the case page's asset card (#6307, #6338): the row states as the page names them, the per-source
 * state words, why a row is in its state, what closes the case, and the rows shown with or without the assets no
 * affected product runs on.
 *
 * The row state itself is the backend's (`ctem_case_asset_table.row_state`, one rule): the page never re-derives it,
 * it only names it and explains it from the same row's data, in the catalog's words (never the backend's sentence).
 */
import type {
  CtemCaseAssetOtherProduct,
  CtemCaseAssetRow,
  CtemCaseAssetRowState,
  CtemCaseAssetSource,
  CtemCaseAssetSourceState,
  CtemCaseAssetTable,
} from "@/hooks/api/useCtemCasesApi";
import type { HotTone } from "@/components/ui/tone-badge";

/** The one state of a row, its plain label (#6338). @i18n-keys */
export const ROW_STATE_LABEL = {
  exposed: "Exposed (asset state)",
  fix_unknown: "Fix unknown (asset state)",
  no_data: "No data (asset state)",
  accepted: "Accepted (asset state)",
  fixed: "Fixed (asset state)",
  not_affected: "Not affected (asset state)",
} as const satisfies Record<CtemCaseAssetRowState, string>;

/** Worst first: the order the table sorts and the filter lists. */
export const ROW_STATE_RANK: Record<CtemCaseAssetRowState, number> = { exposed: 0, fix_unknown: 1, no_data: 2, accepted: 3, fixed: 4, not_affected: 5 };

export const ROW_STATE_TONE: Record<CtemCaseAssetRowState, HotTone> = {
  exposed: "orange",
  fix_unknown: "yellow",
  no_data: "neutral",
  accepted: "blue",
  fixed: "green",
  not_affected: "neutral",
};

/** The per-source states as the tooltip and the drawer name them. @i18n-keys */
export const SOURCE_STATE_LABEL = {
  open: "Open (finding)",
  fixed: "Fixed (finding)",
  unread: "Could not be read",
} as const satisfies Record<CtemCaseAssetSourceState, string>;

/** Open first, then a source that could not be read, then Fixed. */
const SOURCE_STATE_RANK: Record<CtemCaseAssetSourceState, number> = { open: 0, unread: 1, fixed: 2 };

/** A row's sources, the open ones first: the first is the one the badge and its tooltip lead with. */
export function sourcesByState(sources: readonly CtemCaseAssetSource[]): CtemCaseAssetSource[] {
  return [...sources].sort((a, b) => SOURCE_STATE_RANK[a.state] - SOURCE_STATE_RANK[b.state]);
}

/** The latest `last_seen` of the sources in *state*, null when none is dated. */
function newestSeen(sources: readonly CtemCaseAssetSource[], state: CtemCaseAssetSourceState): string | null {
  const dates = sources.filter((s) => s.state === state && s.last_seen).map((s) => s.last_seen as string);
  return dates.length > 0 ? dates.reduce((a, b) => (a > b ? a : b)) : null;
}

/** Whether ISO stamp *a* is strictly before *b*; an unknown side never is. */
function isBefore(a: string | null | undefined, b: string | null | undefined): boolean {
  return Boolean(a && b && a < b);
}

/** The device's other products, the ones still reported open first. */
export function otherProductsByState(row: CtemCaseAssetRow): CtemCaseAssetOtherProduct[] {
  const others = row.other_products ?? [];
  return [...others.filter((o) => o.state === "exposed"), ...others.filter((o) => o.state !== "exposed")];
}

/**
 * The other product that makes an Exposed row exposed (#6477), null when the case product does. The state is the
 * backend's; this follows the order of `row_state` only to name which product it rests on.
 */
export function exposingProduct(row: CtemCaseAssetRow): CtemCaseAssetOtherProduct | null {
  const other = otherProductsByState(row)[0];
  if (row.state !== "exposed" || other?.state !== "exposed") return null;
  const retest = row.validated;
  const open = row.sources.some((s) => s.state === "open");
  if (retest?.status === "fixed" && (!open || isBefore(newestSeen(row.sources, "open"), retest.at))) return other;
  if (retest?.status === "below_fixed" || open) return null;
  if (row.version_status === "below_fixed") {
    // A source that reports the case product fixed after the inventory's reading wins over that reading.
    const fixedSeen = newestSeen(row.sources, "fixed");
    return fixedSeen && (!row.reading_at || isBefore(row.reading_at, fixedSeen)) ? other : null;
  }
  return other;
}

/** The version the case product is exposed on: the retest's reading, else the one an open source reports. */
function exposedVersion(row: CtemCaseAssetRow): string | null {
  if (row.state !== "exposed") return null;
  if (row.validated?.status === "below_fixed") return row.validated.version;
  return row.sources.find((s) => s.state === "open")?.installed_version ?? null;
}

/** What the Running version and Fixed version cells of a row show: one line, the product that explains its state first. */
export interface AssetLine {
  running: string[];
  fixed: string | null;
}

/**
 * One row's versions (#6477): the product that explains the state leads, the device's others follow, and the fixed
 * version is the leading product's own, null when it is not known. `unnamed` names a product its source does not.
 */
export function assetLine(row: CtemCaseAssetRow, unnamed: string): AssetLine {
  const label = (o: CtemCaseAssetOtherProduct) => {
    const product = o.product || unnamed;
    const version = o.installed_version ?? "";
    return version.startsWith(product) ? version : `${product} ${version}`.trim();
  };
  const exposing = exposingProduct(row);
  const others = otherProductsByState(row);
  let own = row.running_versions;
  if (!exposing) {
    const version = exposedVersion(row);
    const at = version ? own.findIndex((v) => v === version || v.endsWith(` ${version}`)) : -1;
    if (at > 0) own = [own[at], ...own.filter((_, i) => i !== at)];
    // Reported open with no version read: its name still leads, so its fix never sits beside another product.
    const reported = row.sources.find((s) => s.state === "open")?.product;
    if (own.length === 0 && others.length > 0 && row.state === "exposed" && reported) own = [reported];
  }
  const lead = exposing ?? (own.length === 0 ? (others[0] ?? null) : null);
  const labels = lead ? [label(lead), ...own, ...others.filter((o) => o !== lead).map(label)] : [...own, ...others.map(label)];
  const seen = new Set<string>();
  const running = labels.filter((text) => {
    const key = text.toLowerCase();
    return seen.has(key) ? false : Boolean(seen.add(key));
  });
  return { running, fixed: lead ? lead.fixed_version : row.fixed_version };
}

/** Every source behind a row, the ones its state rests on first: the case product's, then the other products'. */
export function rowSources(row: CtemCaseAssetRow): CtemCaseAssetSource[] {
  const exposing = exposingProduct(row);
  const rest = otherProductsByState(row).filter((o) => o !== exposing);
  return [...sourcesByState(exposing?.sources ?? []), ...sourcesByState(row.sources), ...rest.flatMap((o) => sourcesByState(o.sources))];
}

/** Why a row is in its state, the sentences the tooltip and the panel write (#6338). @i18n-keys */
export const STATE_REASON = {
  accepted: "Risk accepted on this asset",
  retestBelow: "{source} read {version}, below the fix",
  retestBelowAnon: "A retest read {version}, below the fix",
  sourceOpen: "{source} reports it open",
  otherOpen: "{product} is still reported open on this device",
  otherOpenAnon: "Another product is still reported open on this device",
  belowFix: "Runs a version below the fix",
  retestFixed: "{source} read {version}, at or above the fix",
  retestFixedAnon: "A retest read {version}, at or above the fix",
  atFix: "Runs a version at or above the fix",
  sourceFixed: "{source} reports it fixed",
  notAffected: "The inventory reads the device and the product is not on it",
  fixUnknown: "Version read, no fixed version known for this product or platform",
  notInInventory: "Not in the inventory, and no source reports it",
  silent: "No source has read the device since {date}",
  noSource: "No source reports this product on the device",
} as const;

/** A catalog key and its values: the sentence the page writes for a row's state. */
export interface StateReason {
  key: string;
  values?: Record<string, string>;
}

/**
 * Why a row is in its state (#6338), from the row's own data: the source that reports it, the retest that read it, or
 * the reading against the fix. `source` names a provider as the page does.
 */
export function stateReason(row: CtemCaseAssetRow, source: (provider: string) => string, date: (iso: string) => string = (iso) => iso): StateReason {
  const open = row.sources.find((s) => s.state === "open");
  const fixedAt = row.sources.find((s) => s.state === "fixed");
  const otherOpen = exposingProduct(row);
  const retest = row.validated;
  const retestBy = retest?.provider ? source(retest.provider) : null;
  switch (row.state) {
    case "accepted":
      return { key: STATE_REASON.accepted };
    case "exposed":
      if (otherOpen?.product) return { key: STATE_REASON.otherOpen, values: { product: otherOpen.product } };
      if (otherOpen) return { key: STATE_REASON.otherOpenAnon };
      if (retest?.status === "below_fixed")
        return retestBy
          ? { key: STATE_REASON.retestBelow, values: { source: retestBy, version: retest.version } }
          : { key: STATE_REASON.retestBelowAnon, values: { version: retest.version } };
      if (open) return { key: STATE_REASON.sourceOpen, values: { source: source(open.provider) } };
      return { key: STATE_REASON.belowFix };
    case "fixed":
      if (retest?.status === "fixed")
        return retestBy
          ? { key: STATE_REASON.retestFixed, values: { source: retestBy, version: retest.version } }
          : { key: STATE_REASON.retestFixedAnon, values: { version: retest.version } };
      if (row.version_status === "fixed") return { key: STATE_REASON.atFix };
      if (fixedAt) return { key: STATE_REASON.sourceFixed, values: { source: source(fixedAt.provider) } };
      return { key: STATE_REASON.atFix };
    case "not_affected":
      return { key: STATE_REASON.notAffected };
    case "fix_unknown":
      return { key: STATE_REASON.fixUnknown };
    case "no_data":
      if (!row.in_inventory) return { key: STATE_REASON.notInInventory };
      return row.state_at ? { key: STATE_REASON.silent, values: { date: date(row.state_at) } } : { key: STATE_REASON.noSource };
  }
}

/** The short reason a "No data" badge carries beside it (#6338: "No data" never stands alone). @i18n-keys */
export const NO_DATA_SHORT = {
  not_in_inventory: "Not in inventory (no data reason)",
  silent: "Silent (no data reason)",
  no_source: "No source (no data reason)",
} as const;

export function noDataShort(row: CtemCaseAssetRow): keyof typeof NO_DATA_SHORT | null {
  if (row.state !== "no_data") return null;
  if (!row.in_inventory) return "not_in_inventory";
  return row.state_at ? "silent" : "no_source";
}

/** What closes the case, counted from its rows (#6338), the counts the closing line writes. */
export interface ClosingCounts {
  /** Exposed rows no source reports open: they close when the device reaches the fix. */
  below: number;
  /** Exposed rows a source still reports open (on the case product or another one). */
  bySource: number;
  fixUnknown: number;
  /** Rows with no data, plus the devices named by an id only. */
  noData: number;
  /** The one fix every "below" row targets, when they share one. */
  fix: string | null;
  rows: number;
}

export function closingCounts(table: CtemCaseAssetTable): ClosingCounts {
  let below = 0;
  let bySource = 0;
  let fixUnknown = 0;
  let noData = table.ids_only?.count ?? 0;
  const fixes = new Set<string>();
  for (const row of table.rows) {
    if (row.state === "exposed") {
      const reported = row.sources.some((s) => s.state === "open") || (row.other_products ?? []).some((o) => o.state === "exposed");
      if (reported) bySource += 1;
      else {
        below += 1;
        if (row.fixed_version) fixes.add(row.fixed_version);
      }
    } else if (row.state === "fix_unknown") fixUnknown += 1;
    else if (row.state === "no_data") noData += 1;
  }
  return { below, bySource, fixUnknown, noData, fix: fixes.size === 1 ? [...fixes][0] : null, rows: table.rows.length };
}

/**
 * The rows shown: every row but the Not affected ones, which the switch adds. Visibility follows the row's state,
 * never `affected`: the backend sets `affected` false on Fixed and Accepted rows too, and those stay in view.
 */
export function shownAssetRows(table: CtemCaseAssetTable, showNotAffected: boolean): CtemCaseAssetRow[] {
  return showNotAffected ? table.rows : table.rows.filter((r) => r.state !== "not_affected");
}
