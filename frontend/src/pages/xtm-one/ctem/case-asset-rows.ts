// SPDX-License-Identifier: Apache-2.0

/**
 * The pure half of the case page's asset card (#6307, #6338): the row states as the page names them, the per-source
 * state words, why a row is in its state, what closes the case, the rows the table opens on (the devices still to act
 * on, #6693) and why it can list more devices than the header counts.
 *
 * The row state itself is the backend's (`ctem_case_asset_table.row_state`, one rule): the page never re-derives it,
 * it only names it and explains it from the same row's data, in the catalog's words (never the backend's sentence).
 */
import type {
  CtemCaseAssetCheck,
  CtemCaseAssetClosingChecks,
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
  not_proven: "Fix not proven (asset state)",
  old_reading: "Old reading (asset state)",
  fix_unknown: "Fix unknown (asset state)",
  to_check: "To check (asset state)",
  no_data: "No data (asset state)",
  mitigated: "Mitigated (asset state)",
  accepted: "Accepted (asset state)",
  closed: "Closed (asset state)",
  fixed: "Fixed (asset state)",
  not_exposed: "Not exposed (asset state)",
  not_affected: "Not affected (asset state)",
} as const satisfies Record<CtemCaseAssetRowState, string>;

/** Worst first: the order the table sorts and the filter lists. */
export const ROW_STATE_RANK: Record<CtemCaseAssetRowState, number> = {
  exposed: 0,
  not_proven: 1,
  old_reading: 2,
  fix_unknown: 3,
  to_check: 4,
  no_data: 5,
  mitigated: 6,
  accepted: 7,
  closed: 8,
  fixed: 9,
  not_exposed: 10,
  not_affected: 11,
};

export const ROW_STATE_TONE: Record<CtemCaseAssetRowState, HotTone> = {
  exposed: "orange",
  not_proven: "yellow",
  old_reading: "yellow",
  fix_unknown: "yellow",
  to_check: "yellow",
  no_data: "neutral",
  mitigated: "blue",
  accepted: "blue",
  // #7240: neutral, never the green of a proven fix.
  closed: "neutral",
  fixed: "green",
  not_exposed: "green",
  not_affected: "neutral",
};

/** The per-source states as the tooltip and the drawer name them. @i18n-keys */
const SOURCE_STATE_LABEL = {
  open: "Open (finding)",
  not_proven: "No longer listed (finding)",
  // #6698: the source only lists the asset; nothing was read open on it.
  listed: "Listed only (finding)",
  ignored: "Ignored (finding)",
  deleted: "Deleted (finding)",
  fixed: "Fixed (finding)",
  unread: "Could not be read",
} as const satisfies Record<CtemCaseAssetSourceState, string>;

/** A finding its source may still list, on a record the source replaced (#6688). @i18n-key */
const REPLACED_RECORD_LABEL = "On a replaced record (finding)";

/** The label of a source's finding state, the two readings of "not proven" told apart. */
export function sourceStateLabel(source: Pick<CtemCaseAssetSource, "state" | "not_assessed">) {
  return source.state === "not_proven" && source.not_assessed ? REPLACED_RECORD_LABEL : SOURCE_STATE_LABEL[source.state];
}

export const SOURCE_STATE_TONE: Record<CtemCaseAssetSourceState, HotTone> = { open: "orange", not_proven: "yellow", listed: "neutral", unread: "neutral", ignored: "neutral", deleted: "neutral", fixed: "green" };

/** Open first, then a finding not proven fixed, then an asset only listed, then a source that could not be read, then one that dropped the finding, then Fixed. */
const SOURCE_STATE_RANK: Record<CtemCaseAssetSourceState, number> = { open: 0, not_proven: 1, listed: 2, unread: 3, ignored: 4, deleted: 5, fixed: 6 };

/** What the sources of another product say of it, as a source state. */
export const OTHER_PRODUCT_SOURCE_STATE = {
  exposed: "open",
  not_proven: "not_proven",
  ignored: "ignored",
  deleted: "deleted",
  fixed: "fixed",
} as const satisfies Record<CtemCaseAssetOtherProduct["state"], CtemCaseAssetSourceState>;

/** A row's sources, the open ones first: the first is the one the badge and its tooltip lead with. */
export function sourcesByState(sources: readonly CtemCaseAssetSource[]): CtemCaseAssetSource[] {
  return [...sources].sort((a, b) => SOURCE_STATE_RANK[a.state] - SOURCE_STATE_RANK[b.state]);
}

/** The latest word of the sources in *state*, null when none is dated: the evidence of a finding our rule settled (#6688), else the last listing. */
function newestSeen(sources: readonly CtemCaseAssetSource[], state: CtemCaseAssetSourceState): string | null {
  const dates = sources.filter((s) => s.state === state).flatMap((s) => s.proven_at ?? s.last_seen ?? []);
  return dates.length > 0 ? dates.reduce((a, b) => (a > b ? a : b)) : null;
}

/** The source that ignored or deleted the finding of an asset nothing else reads (#6858), null when none did. */
function droppedBy(row: CtemCaseAssetRow): { provider: string; state: "ignored" | "deleted" } | null {
  for (const { provider, state } of sourcesByState(row.sources)) if (state === "ignored" || state === "deleted") return { provider, state };
  return null;
}

/** Whether ISO stamp *a* is strictly before *b*; an unknown side never is. */
function isBefore(a: string | null | undefined, b: string | null | undefined): boolean {
  return Boolean(a && b && a < b);
}

/** The device's other products, the ones still reported open first, then the ones not proven fixed. */
export function otherProductsByState(row: CtemCaseAssetRow): CtemCaseAssetOtherProduct[] {
  const rank = (o: CtemCaseAssetOtherProduct) => SOURCE_STATE_RANK[OTHER_PRODUCT_SOURCE_STATE[o.state]];
  return [...(row.other_products ?? [])].sort((a, b) => rank(a) - rank(b));
}

/** The finding a "Fix not proven" row rests on (#6632), the case product's first, and the other product it is about. */
export function unprovenFinding(row: CtemCaseAssetRow): { source: CtemCaseAssetSource; product: string | null } | null {
  // #6749: a row whose retest and inventory cannot be ordered rests on neither source.
  if (row.state !== "not_proven" || row.validated?.unsettled_by?.length) return null;
  const held = (sources: readonly CtemCaseAssetSource[]) => sources.find((s) => s.state === "not_proven");
  const own = held(row.sources);
  if (own) return { source: own, product: null };
  for (const other of otherProductsByState(row)) {
    const source = held(other.sources);
    if (source) return { source, product: other.product };
  }
  return null;
}

/** The retest a row's state may rest on: one the inventory differs from with no date to order them settles nothing (#6749). */
function settledRetest(row: CtemCaseAssetRow): CtemCaseAssetRow["validated"] {
  return row.validated?.unsettled_by?.length ? null : row.validated;
}

/**
 * The other product that makes an Exposed row exposed (#6477), null when the case product does. The state is the
 * backend's; this follows the order of `row_state` only to name which product it rests on.
 */
export function exposingProduct(row: CtemCaseAssetRow): CtemCaseAssetOtherProduct | null {
  const other = otherProductsByState(row)[0];
  if (row.state !== "exposed" || other?.state !== "exposed") return null;
  const retest = settledRetest(row);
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
  const retest = settledRetest(row);
  if (retest?.status === "below_fixed") return retest.version;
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
function rowSources(row: CtemCaseAssetRow): CtemCaseAssetSource[] {
  const exposing = exposingProduct(row);
  const rest = otherProductsByState(row).filter((o) => o !== exposing);
  return [...sourcesByState(exposing?.sources ?? []), ...sourcesByState(row.sources), ...rest.flatMap((o) => sourcesByState(o.sources))];
}

/** Every provider behind a row, the check its state rests on first (#6581): what the Source filter reads. */
export function rowProviders(row: CtemCaseAssetRow): string[] {
  return [...new Set([...(row.check?.provider ? [row.check.provider] : []), ...rowSources(row).map((s) => s.provider)])];
}

/** What a check answered on the asset (#6581), as the tooltip and the panel name it. @i18n-keys */
export const CHECK_RESULT_LABEL = {
  failed: "Failed (asset check)",
  unnamed: "Failed, asset not named (asset check)",
  test_failed: "Failed (asset check)",
  passed: "Passed (asset check)",
  not_exposed: "Not exposed (asset check)",
  mitigated: "Passed on a mitigation (asset check)",
} as const satisfies Record<CtemCaseAssetCheck["result"], string>;

/** Why a row is in its state, the sentences the tooltip and the panel write (#6338). @i18n-keys */
export const STATE_REASON = {
  accepted: "Risk accepted on this asset",
  retestBelow: "{source} read {version}, below the fix",
  retestBelowAnon: "A retest read {version}, below the fix",
  sourceOpen: "{source} reports it open",
  otherOpen: "{product} is still reported open on this device",
  otherOpenAnon: "Another product is still reported open on this device",
  notProvenSilent: "{source} no longer lists it and the device has been silent since {date}: not proven fixed",
  notProvenBack: "{source} no longer lists it, but has not assessed the device since it came back on {date}: not proven fixed",
  notProven: "{source} no longer lists it, but the device sent no newer data: not proven fixed",
  notAssessed: "{source} has a new record for this device and has not assessed it yet: not proven fixed",
  notAssessedOther: "{source} has a new record for this device and has not assessed {product} on it yet: not proven fixed",
  notProvenOtherSilent: "{source} no longer lists {product} and the device has been silent since {date}: not proven fixed",
  notProvenOtherBack: "{source} no longer lists {product}, but has not assessed the device since it came back on {date}: not proven fixed",
  notProvenOther: "{source} no longer lists {product}, but the device sent no newer data: not proven fixed",
  undatedBelow: "{source} read {version} on {date}, below the fix. The inventory reads {running}, and no date says which is newer: not proven fixed",
  undatedBelowAnon: "A retest read {version} on {date}, below the fix. The inventory reads {running}, and no date says which is newer: not proven fixed",
  undatedFixed: "{source} read {version} on {date}, at or above the fix. The inventory reads {running}, and no date says which is newer: not proven fixed",
  undatedFixedAnon: "A retest read {version} on {date}, at or above the fix. The inventory reads {running}, and no date says which is newer: not proven fixed",
  undatedCleared: "A check by {source} no longer found the exposure on {date}. The inventory reads {running}, and no date says which is newer: not proven fixed",
  belowFix: "Runs a version below the fix",
  oldReading: "Last read below the fix on {date}: the device needs a new reading",
  oldReadingSeen: "Last read below the fix on {date}. {seenBy} saw the device on {seen}: it needs a new reading",
  oldReadingGone: "Last read below the fix on {date}. {source} has not returned the device since {gone}: it needs a new reading",
  oldReadingAside:
    "Last read below the fix on {date}. {source} has not returned the device since {gone}, only the inventory names it and no source has seen it for over {days, plural, one {# day} other {# days}}: the case does not wait for it",
  oldReadingGoneSeen: "Last read below the fix on {date}. {source} has not returned the device since {gone}, but {seenBy} saw it on {seen}: it needs a new reading",
  belowFixOf: "Runs {versions}, below the fix",
  copyBelowFix: "Also has {copy}, below the fix",
  copyBelowFixIn: "Also has {copy} (in {place}), below the fix",
  copyNoFix: "Also has {copy}, no fix known for its release line",
  copyNoFixIn: "Also has {copy} (in {place}), no fix known for its release line",
  retestFixed: "{source} read {version}, at or above the fix",
  retestFixedAnon: "A retest read {version}, at or above the fix",
  atFix: "Runs a version at or above the fix",
  sourceFixed: "{source} reports it fixed",
  currentClean: "{source} no longer finds it on this device's current record",
  notAffected: "The inventory reads the device and the product is not on it",
  fixUnknown: "Version read, no fixed version known for this product or platform",
  buildUnread: "{count, plural, one {{systems}: build not read, so its fix is not confirmed} other {{systems}: builds not read, so their fixes are not confirmed}}",
  noRange: "{version} is later than the fix {fix}, but no affected range is stated, so it is not confirmed",
  noReading: "No current version read on the device, so the fix its source reports is not confirmed",
  noLineFix: "{count, plural, one {No fix recorded for Windows build line {lines}} other {No fix recorded for Windows build lines {lines}}}",
  noProductFix: "{count, plural, one {Runs {versions}, an affected version: no fix recorded on the case} other {Runs {versions}, affected versions: no fix recorded on the case}}",
  noLineAndProductFix:
    "{count, plural, one {No fix recorded for Windows build line {lines}, nor for {versions}, also affected} other {No fix recorded for Windows build lines {lines}, nor for {versions}, also affected}}",
  notInInventory: "Not in the inventory, and no source reports it",
  severalAssets: "{count, plural, one {# inventory asset carries this name} other {# inventory assets carry this name: none is picked}}",
  // An exposed row gives why it is exposed: that no asset is picked explains a missing reading alone.
  severalAssetsBelow:
    "{count, plural, one {# inventory asset carries this name: it runs a version below the fix} other {# inventory assets carry this name: at least one runs a version below the fix}}",
  silent: "No source has read the device since {date}",
  noSoftware: "The inventory lists no software on this device, so it cannot say whether the product is on it",
  signalVersion: "A signal of this case reports version {version}, but the inventory does not list this product on the device",
  noSource: "No source reports this product on the device",
  ignored: "{source} ignored the finding: nothing proves it fixed",
  deleted: "{source} deleted the finding: nothing proves it fixed",
  checkActive: "An active check by {source} proved the exposure",
  checkFailed: "A check by {source} proved the exposure",
  testFailed: "A test by {source} failed on this asset",
  checkPassed: "A check by {source} no longer finds the exposure",
  checkNotExposed: "A check by {source} found it not exposed",
  checkMitigated: "A check by {source} proved a mitigation, not the permanent fix",
  checkUnnamed: "A check by {source} failed without naming which asset is exposed",
  checkUnsettled: "A test by {source} failed, which does not say whether the asset is still exposed",
  notChecked: "Not checked yet: no conclusive check covers this asset",
  listed: "{source} lists it, no open port read on it yet",
  closed: "Every issue of the case on this device is closed, which does not prove a fix",
  closedOn: "Every issue of the case on this device is closed since {date}, which does not prove a fix",
} as const;

/**
 * Why the case closed its last issue on a device (#7240), by how the reason of the `issue_closed` event starts
 * (`ctem_case_rescope`, `ctem_case_loop`). Any other reason reads the sentence with the date alone. @i18n-keys
 */
const CLOSED_REASON = {
  sensor_reporting: "Closed on {date}: a sensor reports the device again",
  sensor_on_possible_match: "Closed on {date}: a sensor reports on an asset that may be the same device",
  agent_reporting: "Closed on {date}: its agent reports again",
  executor_reaches: "Closed on {date}: another executor reaches the device",
  silent_everywhere: "Closed on {date}: no source sees the device, it is offline, which does not prove a fix",
  handed_to_stale: "Closed on {date}: the device is followed as a stale asset",
  pair_split: "Closed on {date}: the two assets were confirmed as two devices",
  seen_again: "Closed on {date}: its source saw the device again",
  "recovered on the control read": "Closed on {date}: the read of the control no longer lists the device",
  "left the case on the control read": "Closed on {date}: the read of the control no longer lists the device",
} as const;

/** The sentence of a device the case closed: its reason in words when it is known, never the stored text. */
function closedReason(closed: { at: string; reason: string | null } | null | undefined, date: (iso: string) => string): StateReason {
  if (!closed) return { key: STATE_REASON.closed };
  const why = (closed.reason ?? "").replace(/^no longer holds: /, "");
  const known = (Object.keys(CLOSED_REASON) as (keyof typeof CLOSED_REASON)[]).find((lead) => why.startsWith(lead));
  return { key: known ? CLOSED_REASON[known] : STATE_REASON.closedOn, values: { date: date(closed.at) } };
}

/** A catalog key and its values: the sentence the page writes for a row's state. */
export interface StateReason {
  key: string;
  values?: Record<string, string | number>;
}

/** Whether several inventory assets carry the row's name and none is picked: what is read is not one computer's (#6705). */
function severalAssets(row: CtemCaseAssetRow): boolean {
  return Boolean(row.ambiguous) && !row.asset_id;
}

/** The sentence of a row whose state rests on a check of the case (#6581). */
function checkReason(check: CtemCaseAssetCheck): string {
  switch (check.result) {
    case "failed":
      if (check.test) return STATE_REASON.testFailed;
      return check.source_mode === "active" ? STATE_REASON.checkActive : STATE_REASON.checkFailed;
    case "passed":
      return STATE_REASON.checkPassed;
    case "not_exposed":
      return STATE_REASON.checkNotExposed;
    case "mitigated":
      return STATE_REASON.checkMitigated;
    case "unnamed":
      return STATE_REASON.checkUnnamed;
    case "test_failed":
      return STATE_REASON.checkUnsettled;
  }
}

/** The sentence naming the older copy that keeps a device open beside a fixed one, and where it is (#6720). */
function copyReason(copy: { name: string; where: string | null }, plain: string, placed: string): StateReason {
  return copy.where ? { key: placed, values: { copy: copy.name, place: copy.where } } : { key: plain, values: { copy: copy.name } };
}

/**
 * Why a row is in its state (#6338), from the row's own data: the source that reports it, the retest that read it, or
 * the reading against the fix. `source` names a provider as the page does; `date` and `list` write in its language.
 */
export function stateReason(
  row: CtemCaseAssetRow,
  source: (provider: string) => string,
  date: (iso: string) => string = (iso) => iso,
  list: (items: string[]) => string = (items) => items.join(", "),
): StateReason {
  if (row.by_check && row.check) return { key: checkReason(row.check), values: { source: source(row.check.provider ?? "") } };
  const open = row.sources.find((s) => s.state === "open");
  const fixedAt = row.sources.find((s) => s.state === "fixed");
  const otherOpen = exposingProduct(row);
  const retest = settledRetest(row);
  const retestBy = retest?.provider ? source(retest.provider) : null;
  const matches = { count: row.inventory_matches ?? 2 };
  switch (row.state) {
    case "accepted":
      return { key: STATE_REASON.accepted };
    case "exposed":
      if (otherOpen?.product) return { key: STATE_REASON.otherOpen, values: { product: otherOpen.product } };
      if (otherOpen) return { key: STATE_REASON.otherOpenAnon };
      if (retest?.status === "below_fixed")
        return retestBy
          ? { key: STATE_REASON.retestBelow, values: { source: retestBy, version: retest.version ?? "" } }
          : { key: STATE_REASON.retestBelowAnon, values: { version: retest.version ?? "" } };
      if (row.second_copy) return copyReason(row.second_copy, STATE_REASON.copyBelowFix, STATE_REASON.copyBelowFixIn);
      if (open) return { key: STATE_REASON.sourceOpen, values: { source: source(open.provider) } };
      if (severalAssets(row)) return { key: STATE_REASON.severalAssetsBelow, values: matches };
      // The reading below its own fix is named when the device runs other products at theirs (#6757).
      return row.below_fix?.length ? { key: STATE_REASON.belowFixOf, values: { versions: list(row.below_fix) } } : { key: STATE_REASON.belowFix };
    case "not_proven": {
      const undated = row.validated;
      if (undated?.unsettled_by?.length) {
        const by = undated.provider ? source(undated.provider) : null;
        const when = { date: undated.at ? date(undated.at) : "", running: list(undated.unsettled_by) };
        // A check that proves the software was removed read no version (#6839).
        if (!undated.version) return { key: STATE_REASON.undatedCleared, values: { source: by ?? "", ...when } };
        const facts = { version: undated.version, ...when };
        const below = undated.status === "below_fixed";
        if (by) return { key: below ? STATE_REASON.undatedBelow : STATE_REASON.undatedFixed, values: { source: by, ...facts } };
        return { key: below ? STATE_REASON.undatedBelowAnon : STATE_REASON.undatedFixedAnon, values: facts };
      }
      const held = unprovenFinding(row);
      const by = { source: source(held?.source.provider ?? ""), ...(held?.product ? { product: held.product } : {}) };
      const { returned_at: back, silent_since: silent, not_assessed: replaced } = held?.source ?? {};
      if (replaced) return { key: held?.product ? STATE_REASON.notAssessedOther : STATE_REASON.notAssessed, values: by };
      if (back) return { key: held?.product ? STATE_REASON.notProvenOtherBack : STATE_REASON.notProvenBack, values: { ...by, date: date(back) } };
      if (silent) return { key: held?.product ? STATE_REASON.notProvenOtherSilent : STATE_REASON.notProvenSilent, values: { ...by, date: date(silent) } };
      return { key: held?.product ? STATE_REASON.notProvenOther : STATE_REASON.notProven, values: by };
    }
    // The reading is no proof of a fix, and no longer a current exposure (#6723): the sentence gives its date, and says
    // whether the case waits for the device.
    case "old_reading": {
      const old = row.old_reading;
      if (!old) return { key: STATE_REASON.belowFix };
      const values: Record<string, string | number> = { date: date(old.at) };
      const seen = old.seen_since;
      if (seen) Object.assign(values, { seenBy: source(seen.source), seen: date(seen.at) });
      // A record with no known source cannot be marked: its sentence keeps to the date.
      if (!old.missing_since || !old.sources[0]) return { key: seen ? STATE_REASON.oldReadingSeen : STATE_REASON.oldReading, values };
      Object.assign(values, { source: source(old.sources[0]), gone: date(old.missing_since) });
      if (!old.holds_close) return { key: STATE_REASON.oldReadingAside, values: { ...values, days: old.stale_after_days } };
      return { key: seen ? STATE_REASON.oldReadingGoneSeen : STATE_REASON.oldReadingGone, values };
    }
    case "fixed":
      if (retest?.status === "fixed")
        return retestBy
          ? { key: STATE_REASON.retestFixed, values: { source: retestBy, version: retest.version ?? "" } }
          : { key: STATE_REASON.retestFixedAnon, values: { version: retest.version ?? "" } };
      if (row.version_status === "fixed" || fixedAt?.settled_by === "version") return { key: STATE_REASON.atFix };
      // Our rule settled it from the device's current record: the source never reported it fixed (#6688).
      if (fixedAt) return { key: fixedAt.settled_by ? STATE_REASON.currentClean : STATE_REASON.sourceFixed, values: { source: source(fixedAt.provider) } };
      return { key: STATE_REASON.atFix };
    case "not_affected":
      return { key: STATE_REASON.notAffected };
    case "fix_unknown": {
      if (row.second_copy) return copyReason(row.second_copy, STATE_REASON.copyNoFix, STATE_REASON.copyNoFixIn);
      // The case holds the fix: what is missing is what confirms it (#7280).
      const missing = row.unconfirmed_fix;
      if (missing?.kind === "build") return { key: STATE_REASON.buildUnread, values: { count: missing.systems.length, systems: list(missing.systems) } };
      if (missing?.kind === "range") return { key: STATE_REASON.noRange, values: { version: missing.version, fix: missing.fix } };
      if (missing?.kind === "reading") return { key: STATE_REASON.noReading };
      // The missing fact is named when the build says which release has no fix on the case (#6721).
      const lines = row.missing_fix_lines ?? [];
      const affected = row.affected_no_fix ?? [];
      if (lines.length > 0 && affected.length > 0)
        return { key: STATE_REASON.noLineAndProductFix, values: { count: lines.length, lines: list(lines), versions: list(affected) } };
      if (lines.length > 0) return { key: STATE_REASON.noLineFix, values: { count: lines.length, lines: list(lines) } };
      return affected.length > 0
        ? { key: STATE_REASON.noProductFix, values: { count: affected.length, versions: list(affected) } }
        : { key: STATE_REASON.fixUnknown };
    }
    case "no_data": {
      if (severalAssets(row)) return { key: STATE_REASON.severalAssets, values: matches };
      const dropped = droppedBy(row);
      if (dropped) return { key: STATE_REASON[dropped.state], values: { source: source(dropped.provider) } };
      if (!row.in_inventory) return { key: STATE_REASON.notInInventory };
      if (row.signal_version) return { key: STATE_REASON.signalVersion, values: { version: row.signal_version } };
      if (row.state_at) return { key: STATE_REASON.silent, values: { date: date(row.state_at) } };
      return { key: row.unread_reason === "no_software_listed" ? STATE_REASON.noSoftware : STATE_REASON.noSource };
    }
    // The three states only a check gives (#6581); a row to check with no check at all has its own sentence.
    case "to_check": {
      const listed = row.sources.find((s) => s.state === "listed");
      return listed ? { key: STATE_REASON.listed, values: { source: source(listed.provider) } } : { key: STATE_REASON.notChecked };
    }
    case "closed":
      return closedReason(row.closed_on_case, date);
    case "mitigated":
    case "not_exposed":
      return { key: STATE_REASON.notChecked };
  }
}

/** The short reason a "To check" badge carries beside it (#6581). @i18n-keys */
const TO_CHECK_SHORT = {
  not_checked: "Not checked yet (to check reason)",
  unnamed: "Failed, asset not named (to check reason)",
  test_failed: "Test failed (to check reason)",
} as const;

/** The short reason a "No data" badge carries beside it (#6338: "No data" never stands alone), or a row whose name several assets carry (#6705). @i18n-keys */
export const NO_DATA_SHORT = {
  several_assets: "Several matches (short reason)",
  not_in_inventory: "Not in inventory (no data reason)",
  silent: "Silent (no data reason)",
  // #6772: the inventory holds the device without any software, so a product missing from it proves nothing.
  no_software: "No software listed (no data reason)",
  // #7056: the case's own signal reports a version the inventory does not list: the two disagree.
  signal_only: "Signal only (no data reason)",
  no_source: "No source (no data reason)",
  // #6858: its source dropped the finding, nothing else reads the asset.
  ignored: "Ignored at the source (no data reason)",
  deleted: "Deleted at the source (no data reason)",
} as const;

export function noDataShort(row: CtemCaseAssetRow): keyof typeof NO_DATA_SHORT | null {
  if (severalAssets(row) && (row.state === "no_data" || (row.state === "exposed" && row.version_status === "below_fixed"))) return "several_assets";
  if (row.state !== "no_data") return null;
  const dropped = droppedBy(row);
  if (dropped) return dropped.state;
  if (!row.in_inventory) return "not_in_inventory";
  if (row.signal_version) return "signal_only";
  if (row.state_at) return "silent";
  return row.unread_reason === "no_software_listed" ? "no_software" : "no_source";
}

/** The catalog key of the short reason drawn beside a "To check" or "No data" badge, or a name several assets carry; else null. */
export function shortReason(row: CtemCaseAssetRow): string | null {
  if (row.state === "to_check") {
    const result = row.by_check ? row.check?.result : undefined;
    return TO_CHECK_SHORT[result === "unnamed" || result === "test_failed" ? result : "not_checked"];
  }
  const short = noDataShort(row);
  return short ? NO_DATA_SHORT[short] : null;
}

/**
 * What a check must say to close the case (#6581), one plural sentence per kind of row, in the backend's order
 * (`ctem_case_asset_table._check_parts`); the counts are the server's. @i18n-keys
 */
export const CHECK_CONDITION = {
  checked: "{count, plural, one {a new check no longer finds the exposure on {shown} device} other {a new check no longer finds the exposure on {shown} devices}}",
  tested: "{count, plural, one {a new test passes on {shown} device} other {a new test passes on {shown} devices}}",
  unnamed:
    "{count, plural, one {a new check clears {shown} device (the last one failed without naming which is exposed)} other {a new check clears {shown} devices (the last one failed without naming which is exposed)}}",
  evaluation: "{count, plural, one {the daily inventory evaluation finds the gap ended on {shown} device} other {the daily inventory evaluation finds the gap ended on {shown} devices}}",
  control_read:
    "{count, plural, one {the read of the control no longer lists {shown} device and a validation confirms it} other {the read of the control no longer lists {shown} devices and a validation confirms it}}",
  validation: "{count, plural, one {a validation passes on {shown} device} other {a validation passes on {shown} devices}}",
  to_check: "{count, plural, one {a check clears {shown} device still to check} other {a check clears {shown} devices still to check}}",
  mitigated: "{count, plural, one {the permanent fix is proven on {shown} device, only mitigated today} other {the permanent fix is proven on {shown} devices, only mitigated today}}",
} as const satisfies Record<Exclude<keyof CtemCaseAssetClosingChecks, "closed" | "unproven">, string>;

/** What closes the case, counted from its rows (#6338), the counts the closing line writes. */
export interface ClosingCounts {
  /** Exposed rows no source reports open: they close when the device reaches the fix. */
  below: number;
  /** Exposed rows a source still reports open (on the case product or another one). */
  bySource: number;
  /** Rows with no proof of a fix: a source stopped listing them (#6632), or no date orders a retest and the inventory (#6749). */
  notProven: number;
  /** Rows last read below the fix on an old reading that still hold the close (#6723). */
  oldReading: number;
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
  let notProven = 0;
  let oldReading = 0;
  let fixUnknown = 0;
  let noData = table.ids_only?.count ?? 0;
  const fixes = new Set<string>();
  for (const row of table.rows) {
    // A row a check proves exposed closes on a new check (#6581), counted by the server in `closing.checks`.
    if (row.state === "exposed" && row.by_check) continue;
    if (row.state === "exposed") {
      const reported = row.sources.some((s) => s.state === "open") || (row.other_products ?? []).some((o) => o.state === "exposed");
      if (reported) bySource += 1;
      else {
        below += 1;
        if (row.fixed_version) fixes.add(row.fixed_version);
      }
    } else if (row.state === "not_proven") notProven += 1;
    else if (row.state === "old_reading") oldReading += row.old_reading?.holds_close === false ? 0 : 1;
    else if (row.state === "fix_unknown") fixUnknown += 1;
    else if (row.state === "no_data") noData += 1;
  }
  return { below, bySource, notProven, oldReading, fixUnknown, noData, fix: fixes.size === 1 ? [...fixes][0] : null, rows: table.rows.length };
}

/**
 * The states that ask nothing more of anyone, the backend's `SETTLED_STATES`: the only ones the table opens without.
 * Everything else is left to act on, so a state added later is in view until it is listed here (#6693).
 */
const SETTLED_ROW_STATES: ReadonlySet<CtemCaseAssetRowState> = new Set<CtemCaseAssetRowState>(["accepted", "closed", "fixed", "not_exposed", "not_affected"]);

/** What the reader asked of the table: its switch, its search and its filters, read from the URL. */
export interface AssetRowsAsk {
  showSettled: boolean;
  search: string;
  states: readonly string[];
  providers: readonly string[];
}

export interface AssetRowsView {
  /** The rows the table receives, before its own search and filters. */
  rows: CtemCaseAssetRow[];
  /** The settled devices the switch covers, the ones past the server's cap included; 0 when there is nothing to switch. */
  settled: number;
  /** The search or a filter reads every row whatever the switch says. */
  everyRow: boolean;
}

/**
 * The rows of the asset table (#6693): the devices still to act on, the settled ones behind the switch. Every row is
 * given when none is left to act on (never an empty table), when a State filter or a search is on (both reach every
 * device), and when the Source filter names a source only settled devices have. Visibility follows the row's state,
 * never `affected`.
 */
export function assetRowsView(table: CtemCaseAssetTable, ask: AssetRowsAsk): AssetRowsView {
  const toActOn = table.rows.filter((r) => !SETTLED_ROW_STATES.has(r.state));
  const listed = table.rows.length - toActOn.length;
  if (listed === 0 || toActOn.length === 0) return { rows: table.rows, settled: 0, everyRow: false };
  // Counted by the server over every row, the ones past its cap included.
  const counted = [...SETTLED_ROW_STATES].reduce((sum, state) => sum + (table.state_counts?.[state] ?? 0), 0);
  const settledSourceOnly = ask.providers.length > 0 && !toActOn.some((r) => rowProviders(r).some((p) => ask.providers.includes(p)));
  const everyRow = ask.search.trim() !== "" || ask.states.length > 0 || settledSourceOnly;
  return { rows: everyRow || ask.showSettled ? table.rows : toActOn, settled: Math.max(listed, counted), everyRow };
}

/** Why a device that is not on the case is listed beside it (#6724). @i18n-keys */
const ADDED_REASON = {
  joined: "Below the fix in the inventory",
  finding: "Named by a finding",
  validation: "Named by a validation",
} as const;

/** The catalog key of what added *row*; null on a device the case's issues name. */
export function addedReason(row: CtemCaseAssetRow): string | null {
  if (row.joined) return ADDED_REASON.joined;
  return row.added_by ? ADDED_REASON[row.added_by] : null;
}

/** What the close waits for on the devices that are not on the case (#6724), per count of `closing`. @i18n-keys */
export const ADDED_CONDITION = {
  added_joined: "{shown} the inventory reads below the fix",
  added_finding: "{shown} with a finding still open",
  added_validation: "{shown} no check has cleared",
} as const;

/** The table of the case's own devices, and the rows listed beside it (#6724). */
export function splitByCase(table: CtemCaseAssetTable): { own: CtemCaseAssetTable; added: CtemCaseAssetRow[] } {
  const added = table.rows.filter((r) => r.on_case === false);
  return { own: added.length > 0 ? { ...table, rows: table.rows.filter((r) => r.on_case !== false) } : table, added };
}

/** The devices of the case still to act on: the server's count, else its unsettled rows. */
export function toActOnCount(own: CtemCaseAssetTable): number {
  return own.to_act_on ?? own.rows.filter((r) => !SETTLED_ROW_STATES.has(r.state)).length;
}
