// SPDX-License-Identifier: Apache-2.0

/**
 * The one asset table of a case page (#6307): one row per asset of the case, from the case read's `asset_table`
 * (`GET /ctem-cases/{id}`), never a second request. It replaces the Issues, Findings, Affected assets and "Named in
 * evidence, not in inventory" sections, which showed the same assets four times and could contradict each other.
 *
 * #6338: each row carries ONE state the backend derives (`row_state`): Exposed, Fix unknown, No data (with its reason),
 * Accepted, Fixed, Not affected, drawn as one badge; the version status and the per-source chip that could contradict
 * it are gone. Hovering the badge explains it (source, product, version seen, fixed version, finding state, first and
 * last seen, why this state); pressing it opens the finding in a panel with its link at the source; the rest of the
 * row still opens the device page. One asset is one line whatever its number of products (#6477): Running version leads
 * with the product that explains the state, Fixed version is that product's fix, and the badge's tooltip and panel hold
 * each product's finding. A line above the table says what closes the case, counted from the same rows.
 *
 * #6581: on a case no version closes (an exposed port, a control to restore) the rows rest on the case's own checks:
 * the badge, its tooltip, its panel, the Source filter and Last seen name the check, the columns no row can fill are
 * left out, and the closing line asks for a new check, never for a version.
 *
 * #6693: the table opens on the assets still to act on; one switch adds the settled ones (accepted, fixed, not exposed,
 * not affected). A search and the State filter reach every asset.
 *
 * #6724: the table and its counts are the devices of the case, the number its title and header give. A device no issue
 * of the case names (the inventory reads it below the fix, a finding or a validation names it) is listed in a group of
 * its own under the table, open while one of its devices is still to act on, and the closing line names both groups.
 */
import { useState, type ReactNode } from "react";
import { Icon } from "@filigran/design-system";
import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { DisclosureSummary } from "@/components/ui/disclosure";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { Switch } from "@/components/ui/switch";
import { ToneBadge } from "@/components/ui/tone-badge";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseAssetRow, CtemCaseAssetRowState, CtemCaseAssetSource, CtemCaseAssetTable, CtemCaseDeviceList, CtemCaseTitleVersionGap } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { exactCount, formatCount, formatPercent, isCompacted } from "@/lib/number-format";
import { signalProviderName } from "@/lib/signal-provider-name";
import { CaseAssetFindingDrawer } from "./CaseAssetFindingDrawer";
import { CaseDeviceListStatus } from "./CaseDeviceListStatus";
import {
  ADDED_CONDITION,
  CHECK_CONDITION,
  CHECK_RESULT_LABEL,
  OTHER_PRODUCT_SOURCE_STATE,
  ROW_STATE_LABEL,
  ROW_STATE_RANK,
  ROW_STATE_TONE,
  STATE_REASON,
  addedReason,
  assetLine,
  assetRowsView,
  closingCounts,
  exposingProduct,
  otherProductsByState,
  rowProviders,
  shortReason,
  sourceStateLabel,
  sourcesByState,
  splitByCase,
  stateReason,
  toActOnCount,
  unprovenFinding,
} from "./case-asset-rows";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { cvssCellText } from "./case-cvss-line";
import { kevCsv, kevLabel, kevRank } from "./case-kev";
import { severityLabelKey } from "./ctem-viz";
import { INVENTORY_PATH } from "./inventory";
import { SourceLogo } from "./inventory-icons";

/** The prefix of the table's URL keys. */
const URL_PREFIX = "at_";

/** The prefix of the URL keys of the devices that are not on the case. */
const ADDED_URL_PREFIX = "aa_";

/** The URL key of the switch that adds the settled assets: the name it had when it added the Not affected ones, so an old link still opens every row. */
const SHOW_SETTLED_PARAM = `${URL_PREFIX}apart`;

/** The reason whose sentence already carries its date. */
const DATED_REASON = STATE_REASON.silent;

function assetHref(row: CtemCaseAssetRow): string | undefined {
  return row.in_inventory && row.asset_id ? `${INVENTORY_PATH}/assets/${encodeURIComponent(row.asset_id)}` : undefined;
}

/** One label and its value in the state tooltip; nothing when the value is unknown. */
function TipFact({ label, value }: { label: string; value: string | null | undefined }) {
  if (!value) return null;
  return (
    <>
      <dt className="text-default-secondary">{label}</dt>
      <dd className="min-w-0 break-words">{value}</dd>
    </>
  );
}

/** The structured explanation of a row's state (Sam, 20 Dec 2026): why, then what each source reports. */
function StateTipBody({ row }: { row: CtemCaseAssetRow }) {
  const { t_i18n, intl } = useFormatter();
  const date = (at: string | null | undefined) => (at ? intl.formatDate(at, { dateStyle: "medium" }) : null);
  const reason = stateReason(row, (p) => signalProviderName(p, t_i18n), (at) => date(at) ?? at, (items) => formatList(items, intl.locale));
  const values = reason.values;
  const sources = sourcesByState(row.sources);
  const source = (s: CtemCaseAssetSource) => (
    <dl key={`${s.provider}:${s.product ?? ""}`} className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5" data-testid="ctem-case-asset-state-tip-source">
      <TipFact label={t_i18n("Source")} value={signalProviderName(s.provider, t_i18n)} />
      <TipFact label={t_i18n("Product")} value={s.product} />
      <TipFact label={t_i18n("Version seen")} value={s.installed_version} />
      <TipFact label={t_i18n("Fixed version")} value={s.fixed_version ?? row.fixed_version} />
      <TipFact label={t_i18n("Finding state")} value={t_i18n(sourceStateLabel(s))} />
      <TipFact label={t_i18n("First seen")} value={date(s.first_seen)} />
      <TipFact label={t_i18n("Last listed")} value={date(s.last_seen)} />
    </dl>
  );
  // The product that makes the row exposed comes first, then the case product's sources, then the device's others.
  const exposing = exposingProduct(row);
  const others = otherProductsByState(row);
  const other = (o: (typeof others)[number], i: number) => (
    <dl key={`other:${o.product ?? ""}:${i}`} className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5" data-testid="ctem-case-asset-state-tip-other">
      <TipFact label={t_i18n("Product")} value={o.product || t_i18n("Another product")} />
      <TipFact label={t_i18n("Version seen")} value={o.installed_version} />
      <TipFact label={t_i18n("Fixed version")} value={o.fixed_version} />
      <TipFact
        label={t_i18n("Finding state")}
        value={t_i18n(sourceStateLabel({ state: OTHER_PRODUCT_SOURCE_STATE[o.state], not_assessed: o.sources?.some((s) => s.not_assessed) }))}
      />
    </dl>
  );
  // A check carries its date in its own facts below; a fix not proven and an old reading name their own dates.
  const check = row.by_check ? row.check : null;
  const dated = row.state_at && !check && row.state !== "not_proven" && row.state !== "old_reading" && row.state !== "closed" && reason.key !== DATED_REASON ? date(row.state_at) : null;
  return (
    <span className="flex max-w-[22rem] flex-col gap-2 text-left" data-testid="ctem-case-asset-state-tip">
      <span data-testid="ctem-case-asset-state-tip-why">
        {t_i18n("Why this state: {reason}", {
          reason: dated ? t_i18n("{reason}, read on {date}", { reason: t_i18n(reason.key, values), date: dated }) : t_i18n(reason.key, values),
        })}
      </span>
      {check && (
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5" data-testid="ctem-case-asset-state-tip-check">
          <TipFact label={t_i18n("Source")} value={check.provider ? signalProviderName(check.provider, t_i18n) : null} />
          <TipFact label={t_i18n("Result")} value={t_i18n(CHECK_RESULT_LABEL[check.result])} />
          <TipFact label={t_i18n("Checked on (asset check)")} value={date(check.at)} />
        </dl>
      )}
      {exposing && other(exposing, 0)}
      {sources.length > 0 ? (
        sources.map(source)
      ) : row.running_versions.length === 0 && !row.fixed_version ? null : (
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5">
          <TipFact label={t_i18n("Version seen")} value={row.running_versions.join(", ")} />
          <TipFact label={t_i18n("Fixed version")} value={row.fixed_version} />
        </dl>
      )}
      {others.map((o, i) => (o === exposing ? null : other(o, i)))}
      {sources.length > 0 || others.length > 0 ? (
        <span className="text-default-secondary">{t_i18n("Press to open the finding.")}</span>
      ) : (
        check && <span className="text-default-secondary">{t_i18n("Press to open the check.")}</span>
      )}
    </span>
  );
}

/**
 * The row's one state badge (#6338): the plain label, the mark of the source or the check it rests on, the short
 * reason of a "No data" or a "To check"; a press opens the finding panel, a hover or focus its structured tooltip. A press never opens the device page.
 */
function StateBadge({ row, onOpen }: { row: CtemCaseAssetRow; onOpen: (row: CtemCaseAssetRow) => void }) {
  const { t_i18n, intl } = useFormatter();
  // An old reading (#6723) rests on the inventory source that gave it, and its date is read without a hover.
  const old = row.state === "old_reading" ? row.old_reading : null;
  // A retest no date orders is the first fact of its row's reason (#6749), so its provider leads.
  const undated = row.state === "not_proven" && row.validated?.unsettled_by?.length ? row.validated.provider : null;
  const lead = row.by_check
    ? row.check?.provider
    : old
      ? old.sources[0]
      : undated || (unprovenFinding(row)?.source ?? sourcesByState((exposingProduct(row) ?? row).sources)[0])?.provider;
  const shortKey = shortReason(row);
  const readAt = old ? intl.formatDate(old.at, { dateStyle: "medium" }) : null;
  const short = readAt ?? (shortKey ? t_i18n(shortKey) : null);
  const label = t_i18n(ROW_STATE_LABEL[row.state]);
  // The date alone does not say whether the case waits for the device: the button's name carries the whole reason.
  const why = old ? stateReason(row, (p) => signalProviderName(p, t_i18n), (at) => intl.formatDate(at, { dateStyle: "medium" })) : null;
  return (
    <Tip content={<StateTipBody row={row} />}>
      <button
        type="button"
        onClick={() => onOpen(row)}
        className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-sm text-left outline-none focus-visible:ring-2 focus-visible:ring-focus"
        data-testid="ctem-case-asset-state"
        data-state={row.state}
        data-source={lead ?? undefined}
        aria-label={why ? `${label}: ${t_i18n(why.key, why.values)}` : short ? `${label}: ${short}` : label}
        aria-haspopup="dialog"
      >
        <ToneBadge tone={ROW_STATE_TONE[row.state]} icon={lead ? <SourceLogo source={lead} /> : undefined}>
          {label}
        </ToneBadge>
        {short && <span className="content-compact text-default-secondary">{short}</span>}
      </button>
    </Tip>
  );
}

/** How a sentence writes its counts: compact as drawn, exact in its tooltip. */
type Figure = (count: number) => string;

/** A sentence with compact counts (from 1,000), and its exact numbers in a tooltip when one is compacted. */
export function CountedText({ write }: { write: (figure: Figure) => string }) {
  const { t_i18n, intl } = useFormatter();
  const text = write((count) => formatCount(intl.locale, count));
  const exact = write((count) => exactCount(intl.locale, count));
  return (
    <>
      {text}
      {/* A node, not a string: a tooltip cuts a long string, and the last count would go. */}
      {exact !== text && <InfoTip label={t_i18n("Exact numbers")} content={<span>{exact}</span>} className="ml-1 align-text-bottom" />}
    </>
  );
}

/** "What closes this case" (#6338): one sentence counted from the rows, and the decision a person owes when no path closes it. */
function ClosingLine({ table, onRecordFix, fixMissing }: { table: CtemCaseAssetTable; onRecordFix?: () => void; fixMissing: boolean }) {
  const { t_i18n, intl } = useFormatter();
  /** The devices that are not on the case and are still to act on (#6724). */
  const left = table.closing?.added_left ?? 0;
  // An accepted-risk case does not close: it reopens when the acceptance ends (#6338, point 6).
  if (table.closing?.accepted) {
    const until = table.closing.accepted_until;
    const text = until
      ? t_i18n("The risk is accepted until {date}: the case reopens then, unless the devices are fixed.", {
          date: intl.formatDate(`${until}T00:00:00Z`, { dateStyle: "medium", timeZone: "UTC" }),
        })
      : t_i18n("The risk is accepted: the case reopens when the acceptance ends, unless the devices are fixed.");
    /** The case's own devices past the read's cap: they have no row, and the acceptance covers them like the others. */
    const unlisted = table.closing.not_listed ?? 0;
    const covered = (n: Figure): string =>
      unlisted > 0
        ? t_i18n(
            "{count, plural, one {{closes} {shown} device is not listed here and was not read: the acceptance covers it too.} other {{closes} {shown} devices are not listed here and were not read: the acceptance covers them too.}}",
            { count: unlisted, shown: n(unlisted), closes: text },
          )
        : text;
    return (
      <div className="flex flex-col gap-0.5" data-testid="ctem-case-asset-closing" data-closable="false" data-accepted="true">
        <p>
          <CountedText
            write={(n) =>
              t_i18n("What closes this case: {text}", {
                text:
                  left > 0
                    ? t_i18n(
                        "{count, plural, one {{closes} The acceptance does not cover {shown} device not on this case, still to act on.} other {{closes} The acceptance does not cover {shown} devices not on this case, still to act on.}}",
                        { count: left, shown: n(left), closes: covered(n) },
                      )
                    : covered(n),
              })
            }
          />
        </p>
      </div>
    );
  }
  const checks = table.closing?.checks ?? null;
  // A closed case waits for nothing: it says so, and what it leaves to act on, on the case and beside it (#6724).
  if (table.closing?.closed || checks?.closed) {
    const own = checks ? checks.unproven : (table.closing?.case_left ?? 0);
    // #6858: its source dropped the finding there: nothing to act on, and no fix either.
    const dropped = table.closing?.case_dropped ?? 0;
    const closed = (n: Figure): string => {
      if (own === 0 && dropped > 0) return t_i18n("The case is closed.");
      if (checks)
        return own > 0
          ? t_i18n(
              "{count, plural, one {The case is closed, but no check proves it fixed on {shown} device.} other {The case is closed, but no check proves it fixed on {shown} devices.}}",
              { count: own, shown: n(own) },
            )
          : t_i18n("Every device of the case is fixed, not exposed or accepted: the case is closed.");
      return own > 0
        ? t_i18n(
            "{count, plural, one {The case is closed, but {shown} device of the case is still to act on.} other {The case is closed, but {shown} devices of the case are still to act on.}}",
            { count: own, shown: n(own) },
          )
        : t_i18n("Every device of the case is fixed, not affected or accepted: the case is closed.");
    };
    const withDropped = (n: Figure): string =>
      dropped > 0
        ? t_i18n(
            "{count, plural, one {{closes} The source ignored or deleted the finding on {shown} device: nothing proves it fixed there.} other {{closes} The source ignored or deleted the finding on {shown} devices: nothing proves it fixed there.}}",
            { count: dropped, shown: n(dropped), closes: closed(n) },
          )
        : closed(n);
    const withLeft = (n: Figure): string =>
      left > 0
        ? t_i18n(
            "{count, plural, one {{closes} {shown} device not on this case is still to act on.} other {{closes} {shown} devices not on this case are still to act on.}}",
            { count: left, shown: n(left), closes: withDropped(n) },
          )
        : withDropped(n);
    return (
      <div className="flex flex-col gap-0.5" data-testid="ctem-case-asset-closing" data-closed="true">
        <p>
          <CountedText write={(n) => t_i18n("What closes this case: {text}", { text: withLeft(n) })} />
        </p>
      </div>
    );
  }
  const c = closingCounts(table);
  // The server's counts cover the rows past its cap too.
  const fixUnknown = table.closing?.counts.fix_unknown ?? c.fixUnknown;
  // #7276: the devices the case's evidence requests ask about wait for the answer, never counted again as "no data".
  const asked = table.closing?.asked ?? 0;
  const noData = table.closing ? (table.closing.counts.no_data ?? 0) - (table.closing.asked_no_data ?? 0) + (table.ids_only?.count ?? 0) : c.noData;
  const notProven = table.closing?.counts.not_proven ?? c.notProven;
  // #6723: the old readings that hold the close, and the ones nothing can read again, which do not.
  const oldReading = table.closing?.old_reading?.holding ?? c.oldReading;
  const released = table.closing?.old_reading?.released ?? 0;
  /** The devices of the case past the read's cap: they have no row, and nothing read them (#6385). */
  const notListed = table.closing?.not_listed ?? 0;
  // #7569: the inventory reads a repository on its default branch alone: the other branches the scoping names stay to check.
  const branches = table.closing?.branches_not_read ?? [];
  const branchesUnread = table.closing?.branches_unread ?? false;
  const holds = branchesUnread || asked + fixUnknown + noData + notProven + oldReading + notListed + branches.length > 0;
  // #6724: the devices that are not on the case, named after the case's own: the ones the close waits for, or not.
  const waits = table.closing?.added_holding ?? 0;
  const free = table.closing?.added_free ?? 0;
  const addedUnsettled = table.closing?.added_unsettled ?? 0;
  const addedNoFix = table.closing?.added_fix_unknown ?? 0;
  // #7280: the case holds the fix of these, which a build, a reading of today or an affected range would confirm.
  const { build = 0, range: noRange = 0, reading = 0 } = table.closing?.fix_unconfirmed ?? {};
  const unconfirmed = build + noRange + reading;
  const noFixKnown = fixUnknown - unconfirmed;
  const withAdded = (n: Figure, closes: string): string => {
    let text = closes;
    if (waits > 0) {
      const why = (Object.keys(ADDED_CONDITION) as (keyof typeof ADDED_CONDITION)[]).flatMap((key) => {
        const count = table.closing?.[key] ?? 0;
        return count > 0 ? [t_i18n(ADDED_CONDITION[key], { shown: n(count) })] : [];
      });
      text = t_i18n(
        "{count, plural, one {{closes} The close also waits for {shown} device not on this case: {why}.} other {{closes} The close also waits for {shown} devices not on this case: {why}.}}",
        { count: waits, shown: n(waits), closes: text, why: formatList(why, intl.locale) },
      );
    }
    if (free > 0)
      text = t_i18n(
        "{count, plural, one {{closes} {shown} device not on this case does not hold the close.} other {{closes} {shown} devices not on this case do not hold the close.}}",
        { count: free, shown: n(free), closes: text },
      );
    return text;
  };
  const closes = (n: Figure): string => {
    const conditions: string[] = [];
    if (c.below > 0)
      conditions.push(
        c.fix
          ? t_i18n("{count, plural, one {{shown} device reaches {fix} or later} other {{shown} devices reach {fix} or later}}", { count: c.below, shown: n(c.below), fix: c.fix })
          : t_i18n("{count, plural, one {{shown} device reaches the fix} other {{shown} devices reach the fix}}", { count: c.below, shown: n(c.below) }),
      );
    if (c.bySource > 0)
      conditions.push(
        t_i18n("{count, plural, one {the sources stop reporting it on {shown} device} other {the sources stop reporting it on {shown} devices}}", {
          count: c.bySource,
          shown: n(c.bySource),
        }),
      );
    if (checks)
      for (const kind of Object.keys(CHECK_CONDITION) as (keyof typeof CHECK_CONDITION)[])
        if ((checks[kind] ?? 0) > 0) conditions.push(t_i18n(CHECK_CONDITION[kind], { count: checks[kind] ?? 0, shown: n(checks[kind] ?? 0) }));
    const blockers: string[] = [];
    if (asked > 0)
      blockers.push(
        t_i18n("{count, plural, one {the case waits for an answer on {shown} device its evidence requests ask about} other {the case waits for an answer on {shown} devices its evidence requests ask about}}", {
          count: asked,
          shown: n(asked),
        }),
      );
    if (noFixKnown > 0)
      blockers.push(t_i18n("{count, plural, one {{shown} device has no known fix} other {{shown} devices have no known fix}}", { count: noFixKnown, shown: n(noFixKnown) }));
    if (unconfirmed > 0)
      blockers.push(t_i18n("{count, plural, one {the fix is not confirmed on {shown} device} other {the fix is not confirmed on {shown} devices}}", { count: unconfirmed, shown: n(unconfirmed) }));
    if (noData > 0) blockers.push(t_i18n("{count, plural, one {{shown} device has no data} other {{shown} devices have no data}}", { count: noData, shown: n(noData) }));
    if (notProven > 0)
      blockers.push(t_i18n("{count, plural, one {{shown} device is not proven fixed} other {{shown} devices are not proven fixed}}", { count: notProven, shown: n(notProven) }));
    if (oldReading > 0)
      blockers.push(
        t_i18n(
          "{count, plural, one {{shown} device was last read below the fix and needs a new reading} other {{shown} devices were last read below the fix and need a new reading}}",
          { count: oldReading, shown: n(oldReading) },
        ),
      );
    if (branches.length > 0)
      blockers.push(t_i18n("the scoping names repository branches the inventory does not read ({branches})", { branches: formatList(branches, intl.locale) }));
    // Nothing else is left on the rows: what was not read alone keeps the case open (#6385, #7569).
    const unreadAlone = (notListed > 0 || branchesUnread) && conditions.length === 0 && blockers.length === 0;
    if (notListed > 0)
      blockers.push(
        t_i18n("{count, plural, one {{shown} device is not listed here and was not read} other {{shown} devices are not listed here and were not read}}", {
          count: notListed,
          shown: n(notListed),
        }),
      );
    if (branchesUnread) blockers.push(t_i18n("the repository branches the scoping names could not be read"));
    let text: string;
    if (conditions.length === 0 && blockers.length === 0)
      text =
        // #7240: a device the case closed proves no fix, so "fixed" is never said of it.
        (table.closing?.counts.closed ?? 0) > 0
          ? t_i18n("No device of the case is left to act on.")
          : waits > 0
          ? t_i18n("Every device of the case is fixed, not affected or accepted.")
          : left > 0
            ? t_i18n("Every device of the case is fixed, not affected or accepted: the case closes at its next check.")
            : released > 0
              ? t_i18n("Every other device is fixed, not affected or accepted: the case closes at its next check.")
              : t_i18n("Every device is fixed, not affected or accepted: the case closes at its next check.");
    else if (conditions.length > 0) {
      // Nobody has anything to do when the daily evaluation ends every open issue (#7240).
      const alone = (checks?.evaluation ?? 0) > 0 && conditions.length === 1 && blockers.length === 0 && waits === 0;
      text = t_i18n(alone ? "Closes by itself when {conditions}." : "Closes when {conditions}.", { conditions: formatList(conditions, intl.locale) });
      // One catalog sentence joins the two, so each language sets its own spacing (#6338, UX round 2).
      if (blockers.length > 0) text = t_i18n("{closes} Also: {blockers}.", { closes: text, blockers: formatList(blockers, intl.locale) });
    } else if (unreadAlone) text = t_i18n("No device listed here is left to fix, but {blockers}: the case stays open.", { blockers: formatList(blockers, intl.locale) });
    else if (checks || asked > 0) text = t_i18n("No device is proven exposed, but {blockers}: a person decides.", { blockers: formatList(blockers, intl.locale) });
    else text = t_i18n("No device is left to fix, but {blockers}: a person decides.", { blockers: formatList(blockers, intl.locale) });
    if (released === 0) return withAdded(n, text);
    // The reason is true of these devices alone: a device the case waits for can be missing from its source too.
    text = t_i18n(
      "{count, plural, one {{closes} {shown} device last read below the fix does not hold the close: its source no longer returns it, only the inventory names it and no source has seen it for over {silence}.} other {{closes} {shown} devices last read below the fix do not hold the close: their source no longer returns them, only the inventory names them and no source has seen them for over {silence}.}}",
      {
        count: released,
        shown: n(released),
        closes: text,
        silence: t_i18n("{count, plural, one {# day} other {# days}}", { count: table.closing?.old_reading?.stale_after_days ?? 0 }),
      },
    );
    return withAdded(n, text);
  };
  // #6721: the Windows releases the case holds no fix for, named by their build line.
  const missingLines = table.closing?.missing_fix_lines ?? [];
  // Recording those fixes is the whole decision only when no other device waits for its fix to be confirmed (#7280).
  const recordLines = missingLines.length > 0 && unconfirmed === 0;
  // The Fix unknown devices those fixes do not settle: the sentence never promises more than its action does.
  const withoutLine = recordLines ? (table.closing?.fix_unknown_without_line ?? 0) : 0;
  // #7345: with no fixed version, no reading of a device can settle it: the version is what is missing.
  const versionFirst = fixMissing && !checks && noData > 0;
  const step =
    fixUnknown > 0
      ? recordLines
        ? t_i18n(
            "{count, plural, one {Record the fix of Windows build line {lines}, or accept the risk on those devices.} other {Record the fixes of Windows build lines {lines}, or accept the risk on those devices.}}",
            { count: missingLines.length, lines: formatList(missingLines, intl.locale) },
          )
        : unconfirmed === 0
          ? t_i18n("Set the fixed version of the product, or accept the risk on those devices.")
          : noFixKnown === 0 && noRange === 0
            ? t_i18n("Read the current version of those devices (an inventory sync or a retest), or accept the risk on those devices.")
            : noFixKnown === 0 && noRange === unconfirmed
              ? t_i18n("Have a source state the affected range, or accept the risk on those devices.")
              : t_i18n("Give what the state of each device says is missing, or accept the risk on those devices.")
      : versionFirst
        ? t_i18n("Record the fixed version, so the devices can be compared with it.")
      : noData > 0
        ? t_i18n("Read those devices (an inventory sync or a retest), or set them apart.")
        : notProven > 0
          ? t_i18n("Have those devices report again or retest them, else set them apart or accept the risk.")
          : oldReading > 0
            ? t_i18n("Read those devices again (an inventory sync or a retest), or set them apart.")
            : addedUnsettled > 0
              ? (table.closing?.added_no_range ?? 0) > 0
                ? t_i18n("Give what the state of each device that is not on this case says is missing.")
                : addedNoFix === 0
                  ? t_i18n("Read the devices that are not on this case again.")
                  : addedNoFix === addedUnsettled
                    ? t_i18n("Set the fixed version of the product for the devices that are not on this case.")
                    : t_i18n("Set the fixed version of the product for the devices that are not on this case and lack one, and read the others again.")
              : null;
  // #7276: an answer settles the devices the case asks about alone, so the step of the other devices is said after it.
  const answer = asked > 0 ? t_i18n("Answer the pending evidence requests of the case.") : null;
  const checkBranches =
    branches.length > 0 ? t_i18n("Check the fix on those branches and record a validation, or close the findings at their source.") : null;
  const decision = [answer, step, checkBranches]
    .filter((said): said is string => said !== null)
    .reduce<string | null>((said, next) => (said ? t_i18n("{answer} {step}", { answer: said, step: next }) : next), null);
  const decide = decision
    ? (n: Figure) =>
        withoutLine > 0
          ? t_i18n(
              "{count, plural, one {{decision} Once recorded, {shown} device still has no known fix.} other {{decision} Once recorded, {shown} devices still have no known fix.}}",
              { count: withoutLine, shown: n(withoutLine), decision },
            )
          : decision
    : null;
  return (
    <div className="flex flex-col gap-0.5" data-testid="ctem-case-asset-closing" data-closable={holds || addedUnsettled > 0 ? "false" : "true"}>
      <p>
        <CountedText write={(n) => t_i18n("What closes this case: {text}", { text: closes(n) })} />
      </p>
      {decide && (
        <p className="content-compact text-default-secondary" data-testid="ctem-case-asset-closing-decision">
          <CountedText write={(n) => t_i18n("Decision needed: {decision}", { decision: decide(n) })} />
        </p>
      )}
      {onRecordFix && (noFixKnown > 0 || addedNoFix > 0 || versionFirst) && (
        <div className="pt-1">
          <Button size="sm" variant="outline" onClick={onRecordFix} data-testid="ctem-case-record-fix">
            {t_i18n("Record the fixed version")}
          </Button>
        </div>
      )}
    </div>
  );
}

/** `titleGap`: the version the case's title names when it is not the recorded fix (#6694); the title itself is never changed. */
export function CaseAssetsCard({
  table,
  titleGap = null,
  deviceList,
  onRecordFix,
  fixMissing = false,
  fixEntry,
}: {
  table: CtemCaseAssetTable;
  titleGap?: CtemCaseTitleVersionGap | null;
  /** When the rows were read, and whether newer ones are on their way (#6303). */
  deviceList?: CtemCaseDeviceList;
  /** #7345: opens the fixed version form, set when the viewer may record one now. */
  onRecordFix?: () => void;
  /** #7345: a patch or an upgrade whose fixed version nobody named yet. */
  fixMissing?: boolean;
  /** #7345: the fixed version a person recorded. */
  fixEntry?: ReactNode;
}) {
  const { t_i18n, intl } = useFormatter();
  const [searchParams, setSearchParams] = useSearchParams();
  const [drawerRow, setDrawerRow] = useState<CtemCaseAssetRow | null>(null);
  const showSettled = searchParams.get(SHOW_SETTLED_PARAM) === "1";
  const setShowSettled = (on: boolean) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev);
        if (on) params.set(SHOW_SETTLED_PARAM, "1");
        else params.delete(SHOW_SETTLED_PARAM);
        params.delete(`${URL_PREFIX}page`);
        return params;
      },
      { replace: true },
    );
  // The devices of the case, and the ones listed beside it in a group of their own (#6724).
  const { own, added } = splitByCase(table);
  const view = assetRowsView(own, {
    showSettled,
    search: searchParams.get(`${URL_PREFIX}q`) ?? "",
    states: searchParams.getAll(`${URL_PREFIX}f_state`).filter(Boolean),
    providers: searchParams.getAll(`${URL_PREFIX}f_source`).filter(Boolean),
  });
  const switchLabel = t_i18n("Show settled ({count})", { count: formatCount(intl.locale, view.settled) });
  /** The switch's explanation, with the exact number when its label draws it compact. */
  const settledTip = (text: string) =>
    isCompacted(view.settled) ? (
      <span className="flex flex-col gap-1">
        <span>{text}</span>
        <span>{t_i18n("Exact number: {count}", { count: exactCount(intl.locale, view.settled) })}</span>
      </span>
    ) : (
      text
    );
  const toActOn = toActOnCount(own);
  const notListed = Math.max(0, table.total - own.rows.length);
  const addedTotal = table.added?.total ?? added.length;
  const addedToActOn = table.added?.to_act_on ?? 0;
  const reasonText = (r: CtemCaseAssetRow): string => {
    const reason = stateReason(r, (p) => signalProviderName(p, t_i18n), (at) => intl.formatDate(at, { dateStyle: "medium" }), (items) => formatList(items, intl.locale));
    return t_i18n(reason.key, reason.values);
  };
  const line = (r: CtemCaseAssetRow) => assetLine(r, t_i18n("Another product"));
  const providerList = (providers: string[]) => formatList(providers.map((p) => signalProviderName(p, t_i18n)), intl.locale);

  // The columns a case no version closes leaves out when none of its rows has a value for them (#6581).
  const empty = new Set<string>();
  if (table.led_by_checks) {
    const has = (value: (r: CtemCaseAssetRow) => unknown) => table.rows.some((r) => Boolean(value(r)));
    if (!has((r) => line(r).running.length > 0)) empty.add("running");
    if (!has((r) => line(r).fixed)) empty.add("fixed");
    if (!has((r) => r.severity)) empty.add("severity");
    if (!has((r) => r.cvss != null)) empty.add("cvss");
    if (!has((r) => r.epss != null)) empty.add("epss");
    if (!has((r) => r.kev)) empty.add("kev");
    if (!has((r) => (r.other_products ?? []).length > 0)) empty.add("other_products");
  }
  const allColumns: DataTableColumn<CtemCaseAssetRow>[] = [
    {
      key: "name",
      header: "Asset",
      fill: true,
      // A floor at every width, so a host name of about 14 characters reads whole at 1080 too (UX r1 B2 on #6315).
      className: "min-w-[9.5rem]",
      headerClassName: "min-w-[9.5rem]",
      cell: (r) =>
        r.restricted ? (
          <span className="flex min-w-0 items-center gap-1.5" data-testid="ctem-case-asset-restricted">
            <Icon name="lock" size={16} className="shrink-0 text-default-secondary" aria-hidden />
            <TruncatedText text={r.name} className="block" />
          </span>
        ) : (
          <TruncatedText text={r.name} className="block" />
        ),
      sortValue: (r) => r.name.toLowerCase(),
      csv: (r) => r.name,
    },
    {
      key: "state",
      header: "State",
      // The badge is its own button: pressing it opens the finding, never the device page.
      interactive: true,
      cell: (r) => <StateBadge row={r} onOpen={setDrawerRow} />,
      sortValue: (r) => ROW_STATE_RANK[r.state] ?? 9,
      csv: (r) => `${t_i18n(ROW_STATE_LABEL[r.state])}: ${reasonText(r)}`,
    },
    {
      key: "running",
      header: "Running version",
      // Each version names its product (#6338); the one that explains the row's state leads (#6477).
      cell: (r) => {
        const text = line(r).running.join(", ");
        // Below 56rem the cap stays under 9rem so a two-product row and a French "No data" reason fit 1080 (UX r1 B1 on #6353);
        // above, it grows with the table and still holds a device of many products to its line (#6477). French takes 1011 px
        // for the other columns: 16rem fits from 80rem of table, 26rem from 90rem.
        return text ? <TruncatedText text={text} className="block min-w-0 max-w-[9rem] @4xl:max-w-[14rem] @7xl:max-w-[16rem] @min-[90rem]:max-w-[26rem]" /> : null;
      },
      sortValue: (r) => line(r).running.join(", "),
      csv: (r) => line(r).running.join("; "),
      hideable: true,
    },
    {
      key: "fixed",
      header: "Fixed version",
      // The leading product's fix, never another product's; empty when it is not known.
      cell: (r) => {
        const { fixed } = line(r);
        return fixed ? <span className="whitespace-nowrap">{fixed}</span> : null;
      },
      sortValue: (r) => line(r).fixed ?? "",
      csv: (r) => line(r).fixed ?? "",
      hideable: true,
      // Below 56rem the State column says whether the fix is reached; the version itself is back from Columns (UX r1 B2 on #6315).
      hideBelow: "4xl",
    },
    {
      key: "last_seen",
      header: "Last seen",
      // No last contact known: the date a source last listed a finding, under its own label (#6688).
      cell: (r) =>
        r.last_seen ? (
          <DateTimeCell value={r.last_seen} />
        ) : r.last_listed ? (
          <span className="inline-flex items-baseline gap-1.5 whitespace-nowrap" data-testid="ctem-case-asset-last-listed">
            <span className="content-compact text-default-secondary">{t_i18n("Last listed")}</span>
            <DateTimeCell value={r.last_listed} />
          </span>
        ) : null,
      sortValue: (r) => r.last_seen ?? "",
      csv: (r) => r.last_seen ?? "",
      firstSort: "desc",
      hideable: true,
      // At 1080 the card is under 56rem: Last seen and Severity step aside (back from Columns) so the table never scrolls sideways.
      // With no version column the date of the check has its room at every width (#6581).
      hideBelow: empty.has("running") ? undefined : "4xl",
    },
    // The file keeps the two dates apart, as the cell's label does (#6688).
    { key: "last_listed", header: "Last listed", exportOnly: true, cell: () => null, csv: (r) => r.last_listed ?? "" },
    {
      key: "severity",
      header: "Severity",
      cell: (r) => (r.severity ? <span className="whitespace-nowrap">{t_i18n(severityLabelKey(r.severity))}</span> : null),
      sortValue: (r) => r.severity ?? "",
      csv: (r) => r.severity ?? "",
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "cvss",
      header: "CVSS",
      align: "right",
      cell: (r) => (r.cvss == null ? null : <span className="whitespace-nowrap">{cvssCellText(r.cvss, r.cvss_version, intl.locale, t_i18n)}</span>),
      sortValue: (r) => r.cvss ?? -1,
      csv: (r) => r.cvss ?? "",
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "epss",
      header: "EPSS",
      align: "right",
      cell: (r) => (r.epss == null ? null : formatPercent(intl.locale, r.epss)),
      sortValue: (r) => r.epss ?? -1,
      csv: (r) => r.epss ?? "",
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "kev",
      header: "KEV",
      cell: (r) => <span className="whitespace-nowrap">{t_i18n(kevLabel(r.kev))}</span>,
      sortValue: (r) => kevRank(r.kev),
      csv: (r) => kevCsv(r.kev),
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "other_products",
      header: "Other products",
      // On screen their versions sit in Running version; in the CSV, one cell per row with their fixes and states.
      exportOnly: true,
      cell: () => null,
      csv: (r) => (r.other_products ?? []).map((o) => [o.product, o.installed_version, o.fixed_version, o.state].filter(Boolean).join(" ")).join("; "),
    },
  ];
  const columns = allColumns.filter((c) => !empty.has(c.key));
  // The group says what added each device; its scores step aside for it, still in the Columns pill and the file.
  const addedColumns = columns.flatMap((c): DataTableColumn<CtemCaseAssetRow>[] => {
    if (c.key === "state")
      return [
        c,
        {
          key: "added_by",
          header: "Why it is listed",
          cell: (r) => <span className="whitespace-nowrap">{t_i18n(addedReason(r) ?? "")}</span>,
          sortValue: (r) => addedReason(r) ?? "",
          csv: (r) => t_i18n(addedReason(r) ?? ""),
          hideable: true,
        },
      ];
    return c.key === "cvss" || c.key === "epss" ? [{ ...c, defaultHidden: true }] : [c];
  });

  // Typed filters, as on the Running versions table beside it (UX r1 B4 on #6315): the row state and the source.
  const filtersOf = (rows: CtemCaseAssetRow[]): DataTableFilter<CtemCaseAssetRow>[] => {
    const states = (Object.keys(ROW_STATE_RANK) as CtemCaseAssetRowState[]).filter((s) => rows.some((r) => r.state === s));
    const providers = [...new Set(rows.flatMap(rowProviders))];
    return [
      {
        key: "state",
        label: "State",
        values: (r: CtemCaseAssetRow) => [r.state],
        // Ordinal: worst first, the order the column sorts.
        ordered: true,
        options: states.sort((a, b) => ROW_STATE_RANK[a] - ROW_STATE_RANK[b]).map((s) => ({ value: s, label: t_i18n(ROW_STATE_LABEL[s]) })),
      } satisfies DataTableFilter<CtemCaseAssetRow>,
      // No source pill when no row carries a source: a case read before any source state (lab seed, UX r2 self-check).
      ...(providers.length > 0
        ? [
            {
              key: "source",
              label: "Source",
              values: rowProviders,
              options: providers.map((p) => ({ value: p, label: signalProviderName(p, t_i18n), icon: <SourceLogo source={p} /> })),
            } satisfies DataTableFilter<CtemCaseAssetRow>,
          ]
        : []),
    ];
  };
  const notListedTip = (count: number) =>
    count > 0 && (
      <InfoTip
        label={t_i18n("Assets not listed")}
        content={t_i18n("{count, plural, one {# more asset not listed} other {# more assets not listed}}", { count })}
      />
    );

  return (
    <Card data-testid="ctem-case-asset-table" className="flex flex-col">
      <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-3 space-y-0">
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.affected_assets}>{t_i18n("Assets (case asset table)")}</CaseCardTitleText>
        </CardTitle>
        <CaseDeviceListStatus list={deviceList} />
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        {table.rows.length > 0 && <ClosingLine table={own} onRecordFix={onRecordFix} fixMissing={fixMissing} />}
        {fixEntry}
        {titleGap && titleGap.fixes.length > 0 && (
          <p data-testid="ctem-case-title-version-gap">
            {t_i18n("The title names {named}; the {product} fix recorded on this case is {fixes}.", {
              named: titleGap.named,
              product: titleGap.product,
              fixes: formatList(titleGap.fixes, intl.locale, "disjunction"),
            })}
          </p>
        )}
        {table.total > 0 && (
          <p data-testid="ctem-case-asset-table-total">
            <CountedText
              write={(n) =>
                t_i18n("{count, plural, one {{shown} device on this case, {left} to act on} other {{shown} devices on this case, {left} to act on}}", {
                  count: table.total,
                  shown: n(table.total),
                  left: n(toActOn),
                })
              }
            />
          </p>
        )}
        {(table.matched_at_least ?? 0) > 0 && (
          // #7276: the rows are a sample of the matches: said under the count, never left for the reader to guess.
          <p data-testid="ctem-case-asset-table-sample" className="content-compact text-default-secondary">
            <CountedText
              write={(n) =>
                t_i18n("{count, plural, one {At least {matched} device matched by software name, {shown} listed here} other {At least {matched} devices matched by software name, {shown} listed here}}", {
                  count: table.matched_at_least ?? 0,
                  matched: n(table.matched_at_least ?? 0),
                  shown: n(own.rows.length),
                })
              }
            />
          </p>
        )}
        {table.ids_only && table.ids_only.count > 0 && (
          <p data-testid="ctem-case-asset-table-ids-only" className="content-compact text-default-secondary">
            {table.ids_only.providers.length > 0
              ? t_i18n("{count, plural, one {# signal from {sources} names a device by its ID only} other {# signals from {sources} name devices by their IDs only}}", {
                  count: table.ids_only.count,
                  sources: providerList(table.ids_only.providers),
                })
              : t_i18n("{count, plural, one {# signal names a device by its ID only} other {# signals name devices by their IDs only}}", { count: table.ids_only.count })}
          </p>
        )}
        {table.sources_unread.map((provider) => (
          <p key={provider} data-testid="ctem-case-asset-table-unread" className="content-compact text-feedback-warning-primary">
            {t_i18n("{source} could not be read: its findings are missing from the rows", { source: signalProviderName(provider, t_i18n) })}
          </p>
        ))}
        <DataTable
          fill
          framed={false}
          rows={view.rows}
          columns={columns}
          filters={filtersOf(own.rows)}
          rowKey={(r) => r.asset_id ?? r.name}
          rowHref={assetHref}
          searchFields={(r) => [r.name, ...line(r).running]}
          searchPlaceholder={t_i18n("Search asset")}
          compactSearch
          defaultSort={{ key: "state", direction: "asc" }}
          defaultPageSize={10}
          exportName="ctem-case-assets"
          urlKey={URL_PREFIX}
          totalAll={table.total}
          toolbar={
            view.settled > 0 || notListed > 0 ? (
              <span className="flex items-center gap-3">
                {view.settled > 0 && (
                  <span className="flex shrink-0 items-center gap-2 whitespace-nowrap">
                    <label className="flex items-center gap-2">
                      {view.everyRow ? (
                        <span>{switchLabel}</span>
                      ) : (
                        <InfoLabel content={settledTip(t_i18n("Assets with nothing left to do: fixed, closed on the case, not exposed, not affected or accepted."))}>{switchLabel}</InfoLabel>
                      )}
                      <Switch
                        checked={showSettled || view.everyRow}
                        disabled={view.everyRow}
                        onCheckedChange={setShowSettled}
                        aria-label={switchLabel}
                        data-testid="ctem-case-asset-table-show-settled"
                      />
                    </label>
                    {view.everyRow && (
                      <InfoTip label={t_i18n("Why this switch is on")} content={settledTip(t_i18n("The search or filter in use covers every asset, the settled ones included."))} />
                    )}
                  </span>
                )}
                {notListedTip(notListed)}
              </span>
            ) : undefined
          }
          emptyLabel={t_i18n("No asset")}
          rowTestId="ctem-case-asset-row"
        />
        {addedTotal > 0 && (
          // Open while one of its devices is still to act on: a device below the fix is never one click away (#6724).
          <details open={addedToActOn > 0} className="border-t border-elevation-subtle-soft pt-3" data-testid="ctem-case-asset-added">
            <DisclosureSummary size="block" className="w-fit px-1 font-medium">
              {t_i18n("Not on this case ({count})", { count: formatCount(intl.locale, addedTotal) })}
            </DisclosureSummary>
            <div className="flex flex-col gap-3 pt-2">
              <p className="content-compact text-default-secondary" data-testid="ctem-case-asset-added-note">
                <CountedText
                  write={(n) =>
                    t_i18n(
                      "{count, plural, one {No issue of this case names this device: it is not on the case's ticket, and a risk accepted on the case does not cover it.} other {No issue of this case names these {shown} devices: they are not on the case's ticket, and a risk accepted on the case does not cover them.}}",
                      { count: addedTotal, shown: n(addedTotal) },
                    )
                  }
                />
              </p>
              <DataTable
                framed={false}
                rows={added}
                columns={addedColumns}
                filters={filtersOf(added)}
                rowKey={(r) => r.asset_id ?? r.name}
                rowHref={assetHref}
                searchFields={(r) => [r.name, ...line(r).running]}
                searchPlaceholder={t_i18n("Search asset")}
                compactSearch
                defaultSort={{ key: "state", direction: "asc" }}
                defaultPageSize={10}
                exportName="ctem-case-assets-not-on-case"
                urlKey={ADDED_URL_PREFIX}
                totalAll={addedTotal}
                toolbar={addedTotal > added.length ? notListedTip(addedTotal - added.length) : undefined}
                emptyLabel={t_i18n("No asset")}
                rowTestId="ctem-case-asset-added-row"
              />
            </div>
          </details>
        )}
        {table.added?.unread && (
          <p className="content-compact text-default-secondary" data-testid="ctem-case-asset-added-unread">
            {t_i18n("Devices not on this case were not looked for: the case names more devices than one read of the inventory holds.")}
          </p>
        )}
        <CaseAssetFindingDrawer row={drawerRow} onClose={() => setDrawerRow(null)} />
      </CardContent>
    </Card>
  );
}
