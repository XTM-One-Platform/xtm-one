// SPDX-License-Identifier: Apache-2.0

/**
 * "Affected assets" on a case page (#1176 slice 3b, dev-docs/ctem-cases.md
 * section 4.2quater): one row per asset the caller's visible issues name, with
 * its open issues, KEV and highest CVSS, and for an upgrade case the version of
 * the product it runs, read from the asset inventory (Intune, Defender, an
 * SBOM, OpenAEV), never typed in the software inventory. When the versions do not come
 * from the inventory the card says "Version source: none yet" and asks nothing
 * of the user. A row of an asset the inventory holds opens its overview
 * (CTEM > Inventory, `/ctem/inventory/assets/:id`: software, sources, SBOM);
 * an asset outside the inventory opens nothing.
 *
 * A patch case (#3885, #3897) lists only the assets still exposed by default: an asset the
 * inventory reads on the fix is behind the "Show fixed assets" switch, so the list shrinks as
 * the assets are patched; each row names the newest inventory reading its version comes from
 * ("Version synced": the source and the sync date).
 *
 * A member no affected product runs on (#4331, `affected` false with `apart_reason`) is set apart:
 * out of the exposed total and behind the "Show assets not affected" switch; a row with no product
 * reading dates when each source last saw the asset, and a disagreeing older reading is named in
 * the tooltip.
 */
import { useSearchParams } from "react-router-dom";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { InfoTip } from "@/components/ui/info-tip";
import { Switch } from "@/components/ui/switch";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseAffectedAsset, CtemCaseAffectedAssets } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { formatCount } from "@/lib/number-format";
import { readableAliases } from "@/lib/asset-identifier";
import { cn } from "@/lib/utils";
import { SourceMark, VERSION_STATUS_LABEL, VERSION_STATUS_RANK, versionSourceName } from "./CaseRunningVersions";
import { INVENTORY_PATH } from "./inventory";
import { cvssCellText } from "./case-cvss-line";
import { kevCsv, kevLabel, kevRank, kevValue } from "./case-kev";

/** The asset overview of a row, only when the inventory holds the asset (CTEM-20-UI), whether or not it runs the product (#4039). */
function affectedAssetHref(asset: CtemCaseAffectedAsset): string | undefined {
  return asset.in_inventory && asset.asset_id ? `${INVENTORY_PATH}/assets/${encodeURIComponent(asset.asset_id)}` : undefined;
}

/** Whether the inventory reads the case's product on the asset; an older API without `product_read` meant it by `in_inventory`. */
function productRead(asset: CtemCaseAffectedAsset): boolean {
  return asset.product_read ?? Boolean(asset.in_inventory);
}

/**
 * The same status words as Running versions on the same page (UX r4 B1 on #4372): an asset outside
 * every vulnerable range of a package case is "Not affected" (#4360), never "Below fix".
 */
const STATUS_LABEL: Record<NonNullable<CtemCaseAffectedAsset["status"]>, string> = VERSION_STATUS_LABEL;

/** The status of a member no affected product runs on (#4331). */
const NOT_AFFECTED_LABEL = "Not affected: product not seen";

/** Whether a patch case member is set apart: the inventory reads none of the case's products on it (#4331). */
function setApart(asset: CtemCaseAffectedAsset): boolean {
  return asset.affected === false && asset.apart_reason === "product_not_seen";
}

/**
 * Status steps aside below a 896 px card (the case page at 1080), back from the Columns pill:
 * every row keeps one height and the table never scrolls sideways (design standards s.3, UX r1
 * B2 on #1324). Sources stay: as 16 px marks they take about 60 px (UX r2 B1 on #1324). Status
 * is cut on one line with a tooltip.
 */
const SECONDARY_HIDE_BELOW = "4xl" as const;

/**
 * Running version from a 4xl (896 px) table width: drawn whole on one line from it (the paired half and the stacked
 * card at 1728 and wider, UX r1 B2 on #2758), cut on one line with the design-system tooltip below it (the stacked card
 * at 1080), so a long version never scrolls the table sideways (UX r2 B4 on #2758). The DataTable box is the container.
 * A case paired with Running versions is never capped: pairVersionsAndAssets already bounds its versions to what a
 * 708 px half draws whole. Whole class names, so Tailwind sees them.
 */
const RUNNING_VERSION_CAP = "max-w-[10rem] @4xl:max-w-none";
/**
 * Asset is the primary name column, so it takes the free width of the table (design standards s.3, #5911): the stacked
 * card at 1728 gave about 500 px to the icon-only Sources column while Asset stayed at 88 px. Its cell is a block cut
 * with its tooltip at the width the other columns leave, above a 9.5rem floor (a 20-character host name, as the case
 * Findings table) from a 4xl card up; a 50-character FQDN draws whole at 1728. Below 4xl (the stacked card at 1080)
 * the floor is off: held at 152 px it pushed the table past its 796 px box in es and fr with Other name (UX r1 B1 on
 * #5916), so the name cuts with its tooltip instead and 1080 never scrolls sideways.
 */
const ASSET_NAME_CELL = "block";
const ASSET_NAME_FLOOR = "@4xl:min-w-[9.5rem]";
/**
 * The Other name cap (#5869): a short hostname fits, a longer list cuts with its tooltip so the table never scrolls
 * sideways. 10rem below 4xl left fr at 817 px and es at 830 px in a 796 px box at 1080 (UX r1 B1 on #5874); 7.5rem
 * still left es at 801 px in production (Problemas abiertos with its sort arrow, Fuentes cut), so 7rem (#5869 reopen).
 */
const ALIAS_CAP = "max-w-[7rem] @4xl:max-w-[18rem]";

/** The width rule of the Asset and Running version cells: Asset always fills, Running version uncapped when paired. */
export function affectedAssetCaps(paired: boolean): { asset: string; version: string } {
  return paired
    ? { asset: ASSET_NAME_CELL, version: "whitespace-nowrap" }
    : { asset: ASSET_NAME_CELL, version: RUNNING_VERSION_CAP };
}

const STATUS_RANK: Record<NonNullable<CtemCaseAffectedAsset["status"]>, number> = VERSION_STATUS_RANK;

/**
 * The version cell of an asset: its versions, "Unknown" for an unknown one, "Product not seen on this asset" when the
 * inventory holds the asset but reads no version of the case's product on it, "Several matches" when several
 * inventory assets carry its name (#4417, none guessed; the count is in the tooltip so the label fits the cell), and
 * "Not in the inventory" only when no inventory asset has that name (#4039).
 */
function assetVersionText(asset: CtemCaseAffectedAsset, t: (s: string) => string): string {
  if (!asset.in_inventory) return asset.ambiguous ? t("Several matches") : t("Not in the inventory");
  if (!productRead(asset)) return t("Product not seen on this asset");
  return (asset.versions ?? []).map((v) => (v === "unknown" ? t("Unknown") : v)).join(", ");
}

/** The tooltip of an ambiguous row (#4417): how many inventory assets carry its name, none guessed. */
function ambiguousTip(asset: CtemCaseAffectedAsset, t: (s: string, values?: Record<string, string | number>) => string): string | undefined {
  if (asset.in_inventory || !asset.ambiguous) return undefined;
  return t("{count, plural, one {# inventory asset carries this name} other {# inventory assets carry this name: none is picked}}", {
    count: asset.inventory_matches ?? 2,
  });
}

/** The sync date of a row's version, its source and date in the product tooltip (#3885 point 4); one tab stop per routed row (#12070). */
function SyncedDate({ text, tip }: { text: string; tip: string }) {
  const tabIndex = useTriggerTabIndex();
  return (
    <Tip content={tip}>
      <span className={`whitespace-nowrap ${TIP_WRAP_FOCUS_RING}`} tabIndex={tabIndex} aria-label={tip} data-testid="ctem-case-affected-asset-synced">
        {text}
      </span>
    </Tip>
  );
}

/** The URL key of the "Show fixed assets" switch, under the table's `a_` prefix. */
export const SHOW_FIXED_PARAM = "a_fixed";
/** The URL key of the "Show assets not affected" switch (#4331). */
export const SHOW_APART_PARAM = "a_apart";

/** The assets a table shows: every one, or without those the inventory reads on the fix (#3885) and those set apart (#4331). */
export function shownAssets(assets: CtemCaseAffectedAsset[], showFixed: boolean, showApart = true): CtemCaseAffectedAsset[] {
  return assets.filter((a) => (showFixed || a.status !== "fixed") && (showApart || !setApart(a)));
}

export function CaseAffectedAssets({
  data,
  paired = false,
  analystSources = [],
}: {
  data: CtemCaseAffectedAssets | undefined;
  paired?: boolean;
  /**
   * #6263: the sources the case's exposure read names (UX r1 B1 on #6269): without the inventory, the card
   * names what the analyst read in place, never a pointer to a section the page may not show.
   */
  analystSources?: string[];
}) {
  const { t_i18n, intl } = useFormatter();
  /**
   * The other names of a row's inventory asset a person reads (#5869): its own column, bare identifiers
   * (a device GUID, a hex or numeric id) left out, joined by one translated separator (a comma) (ja 、;
   * UX r1 B2 on #5874: formatList's unit type joins ja with a bare space and adds "et" / "y"). The search and
   * the export keep every alias.
   */
  const aliasText = (asset: CtemCaseAffectedAsset): string =>
    readableAliases(asset.aliases).reduce((previous, next) => (previous ? t_i18n("{previous}, {next}", { previous, next }) : next), "");
  // The switch lives in the URL under the table's prefix, so a reload or a shared link keeps it (UX r1 B1 on #3902).
  const [searchParams, setSearchParams] = useSearchParams();
  const showFixed = searchParams.get(SHOW_FIXED_PARAM) === "1";
  const showApart = searchParams.get(SHOW_APART_PARAM) === "1";
  const setShowApart = (on: boolean) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev);
        if (on) params.set(SHOW_APART_PARAM, "1");
        else {
          params.delete(SHOW_APART_PARAM);
          // A Status filter on "not affected" would leave an empty table once they are hidden.
          const statuses = params.getAll("a_f_status").filter((s) => s !== "not_affected");
          params.delete("a_f_status");
          for (const s of statuses) params.append("a_f_status", s);
        }
        params.delete("a_page");
        return params;
      },
      { replace: true },
    );
  const setShowFixed = (on: boolean) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev);
        if (on) params.set(SHOW_FIXED_PARAM, "1");
        else {
          params.delete(SHOW_FIXED_PARAM);
          // A Status filter on "fixed" would leave an empty table once they are hidden.
          const statuses = params.getAll("a_f_status").filter((s) => s !== "fixed");
          params.delete("a_f_status");
          for (const s of statuses) params.append("a_f_status", s);
        }
        params.delete("a_page");
        return params;
      },
      { replace: true },
    );
  const { asset: assetCap, version: versionCap } = affectedAssetCaps(paired);
  if (!data || data.asset_count === 0) return null;
  const fromInventory = data.version_source === "inventory";
  const apartListed = data.assets.filter(setApart).length;
  const withStatus = fromInventory && data.assets.some((a) => a.status || setApart(a));
  const withReading = fromInventory && data.assets.some((a) => a.version_reading || a.asset_seen?.length);
  // Only a case whose API counts the fixed assets hides them (a patch case); every other case lists them all.
  const fixedListed = data.fixed_count != null ? data.assets.filter((a) => a.status === "fixed").length : 0;
  const rows = shownAssets(data.assets, showFixed || fixedListed === 0, showApart || apartListed === 0);
  // exposed_count leaves the set-apart members out (#4331), asset_count holds them.
  const allShown = showFixed || fixedListed === 0;
  const apartShown = showApart || apartListed === 0;
  const total = allShown
    ? data.asset_count - (apartShown ? 0 : apartListed)
    : (data.exposed_count ?? data.asset_count) + (showApart ? apartListed : 0);
  const sourceNames = (sources: string[]) => sources.map((s) => t_i18n(versionSourceName(s))).join(", ");
  const dateText = (iso: string) => intl.formatDate(iso, { dateStyle: "medium" });
  const readingText = (a: CtemCaseAffectedAsset) => {
    if (a.version_reading) {
      const newest = t_i18n("Version source: {source}, synced {date}", {
        source: sourceNames(a.version_reading.sources),
        date: dateText(a.version_reading.synced_at),
      });
      // Sources disagreeing (#4331): the newest reading wins, the older ones are named.
      const older = (a.older_readings ?? []).map((r) =>
        t_i18n("Older reading: {source}, synced {date}: {versions}", {
          source: sourceNames(r.sources),
          date: dateText(r.synced_at),
          versions: r.versions.join(", "),
        }),
      );
      return [newest, ...older].join("; ");
    }
    // No product reading (#4331): when each source last saw the asset, so a stale asset shows.
    return (a.asset_seen ?? [])
      .map((s) => t_i18n("Asset last seen by {source} on {date}", { source: sourceNames([s.source]), date: dateText(s.seen_at) }))
      .join("; ");
  };
  // The Other name column is drawn only when a listed asset has a name a person reads (#5869).
  const withReadableAlias = data.assets.some((a) => readableAliases(a.aliases).length > 0);
  const syncedAt = (a: CtemCaseAffectedAsset) => a.version_reading?.synced_at ?? a.asset_seen?.[0]?.seen_at ?? "";

  const columns: DataTableColumn<CtemCaseAffectedAsset>[] = [
    {
      key: "name",
      header: "Asset",
      // The primary name column takes the free width (design standards s.3, #5911); cut with its tooltip above its floor.
      fill: true,
      className: ASSET_NAME_FLOOR,
      headerClassName: ASSET_NAME_FLOOR,
      cell: (a) => <TruncatedText text={a.name} className={assetCap} />,
      sortValue: (a) => a.name.toLowerCase(),
      csv: (a) => a.name,
    },
    {
      key: "aliases",
      header: "Other name",
      // #5869: its own column right after Asset, never a second line under the name; cut on one line with the full list in
      // the tooltip. Drawn only when a listed asset has a readable other name; the export keeps every alias, ids included.
      cell: (a) => {
        const text = aliasText(a);
        return text ? <TruncatedText text={text} className={ALIAS_CAP} /> : null;
      },
      sortValue: (a) => aliasText(a).toLowerCase(),
      csv: (a) => (a.aliases ?? []).join("; "),
      exportOnly: !withReadableAlias,
      hideable: true,
    },
    {
      key: "open",
      header: "Open issues",
      align: "right",
      cell: (a) => formatCount(intl.locale, a.open_issue_count),
      sortValue: (a) => a.open_issue_count,
      csv: (a) => a.open_issue_count,
      firstSort: "desc",
    },
    {
      key: "kev",
      header: "KEV",
      cell: (a) => <span className="whitespace-nowrap">{t_i18n(kevLabel(a.kev))}</span>,
      sortValue: (a) => kevRank(a.kev),
      csv: (a) => kevCsv(a.kev),
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "cvss",
      header: "Max CVSS",
      align: "right",
      // The score with the version it was read in when the row names it (#4442), kept on one line.
      cell: (a) => (a.max_cvss == null ? null : (
        <span className="whitespace-nowrap">{cvssCellText(a.max_cvss, a.max_cvss_version, intl.locale, t_i18n)}</span>
      )),
      sortValue: (a) => a.max_cvss ?? -1,
      csv: (a) => a.max_cvss ?? "",
      firstSort: "desc",
      hideable: true,
    },
    ...(fromInventory
      ? [
          {
            key: "version",
            header: "Running version",
            cell: (a: CtemCaseAffectedAsset) => (
              <TruncatedText
                text={assetVersionText(a, t_i18n)}
                tip={ambiguousTip(a, t_i18n)}
                className={cn(versionCap, !(a.in_inventory && productRead(a)) && "text-default-secondary")}
              />
            ),
            sortValue: (a: CtemCaseAffectedAsset) => (a.in_inventory && productRead(a) ? (a.versions ?? []).join(",") : "~"),
            csv: (a: CtemCaseAffectedAsset) => (a.in_inventory && productRead(a) ? (a.versions ?? []).join("; ") : ""),
          } satisfies DataTableColumn<CtemCaseAffectedAsset>,
          ...(withStatus
            ? [
                {
                  key: "status",
                  header: "Status",
                  cell: (a: CtemCaseAffectedAsset) =>
                    setApart(a) ? (
                      <TruncatedText text={t_i18n(NOT_AFFECTED_LABEL)} className="max-w-[12rem] text-default-secondary" />
                    ) : a.status ? (
                      <TruncatedText text={t_i18n(STATUS_LABEL[a.status])} className="max-w-[12rem]" />
                    ) : null,
                  sortValue: (a: CtemCaseAffectedAsset) => (setApart(a) ? 3 : a.status ? STATUS_RANK[a.status] : 9),
                  csv: (a: CtemCaseAffectedAsset) => (setApart(a) ? "not_affected" : (a.status ?? "")),
                  hideable: true,
                  hideBelow: SECONDARY_HIDE_BELOW,
                } satisfies DataTableColumn<CtemCaseAffectedAsset>,
              ]
            : []),
          ...(withReading
            ? [
                {
                  key: "synced",
                  header: "Version synced",
                  // The newest inventory reading wins (#3885 point 3): its date, its source and date in the tooltip;
                  // with no product reading, the asset's newest sighting (#4331).
                  cell: (a: CtemCaseAffectedAsset) =>
                    syncedAt(a) ? <SyncedDate text={dateText(syncedAt(a))} tip={readingText(a)} /> : null,
                  sortValue: (a: CtemCaseAffectedAsset) => syncedAt(a),
                  csv: (a: CtemCaseAffectedAsset) => readingText(a),
                  hideable: true,
                  hideBelow: SECONDARY_HIDE_BELOW,
                } satisfies DataTableColumn<CtemCaseAffectedAsset>,
              ]
            : []),
          {
            key: "sources",
            header: "Sources",
            // The same marks as the Running versions card next to it: one implementation per pattern (UX r2 B1 on #1324).
            cell: (a: CtemCaseAffectedAsset) => (
              // w-max: the column sizes to every mark, so three sources never draw past the card (UX r1 B2 on #5916).
              <span className="flex w-max items-center gap-1.5">
                {(a.sources ?? []).map((s) => (
                  <SourceMark key={s} source={s} />
                ))}
              </span>
            ),
            csv: (a: CtemCaseAffectedAsset) => (a.sources ?? []).map(versionSourceName).join("; "),
            hideable: true,
            // Icons only: the column hugs its marks and the free width goes to Asset (#5911).
          } satisfies DataTableColumn<CtemCaseAffectedAsset>,
        ]
      : []),
  ];

  const filters: DataTableFilter<CtemCaseAffectedAsset>[] = [
    {
      key: "kev",
      label: "KEV",
      values: (a) => [kevValue(a.kev)],
      options: [
        { value: "yes", label: t_i18n("Yes") },
        { value: "no", label: t_i18n("No") },
        ...((data?.assets ?? []).some((a) => a.kev == null) ? [{ value: "unknown", label: t_i18n("Not known") }] : []),
      ],
    },
    ...(withStatus
      ? [
          {
            key: "status",
            label: "Status",
            values: (a: CtemCaseAffectedAsset) => [setApart(a) ? "not_affected" : a.status],
            // While fixed assets are hidden, the Status filter does not offer them (UX r1 A3 on #3902).
            options: [
              ...(Object.keys(STATUS_LABEL) as (keyof typeof STATUS_LABEL)[])
                .filter((s) => s !== "not_affected")
                .filter((s) => s !== "fixed" || showFixed || fixedListed === 0)
                .map((s) => ({ value: s, label: t_i18n(STATUS_LABEL[s]) })),
              // While the members not affected are hidden, the filter does not offer them either (#4331); a package
              // case offers Not affected only when a row is outside every vulnerable range (#4360). A patch case
              // has no range, so the two never meet.
              ...(apartListed > 0 && showApart
                ? [{ value: "not_affected", label: t_i18n(NOT_AFFECTED_LABEL) }]
                : data.assets.some((a) => a.status === "not_affected")
                  ? [{ value: "not_affected", label: t_i18n(STATUS_LABEL.not_affected) }]
                  : []),
            ],
          } satisfies DataTableFilter<CtemCaseAffectedAsset>,
        ]
      : []),
  ];

  return (
    // A flex column, so next to Running versions both cards share the row's height and the pager sits at the bottom (#2750).
    <Card data-testid="ctem-case-affected-assets" className="flex flex-col">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.affected_assets}>{t_i18n("Affected assets")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        {!fromInventory && (
          <p className="text-default-secondary" data-testid="ctem-case-affected-assets-no-version">
            {analystSources.length > 0
              ? t_i18n("Version source: read by the analyst from {sources}", { sources: formatList(analystSources, intl.locale) })
              : t_i18n("Version source: none yet")}
          </p>
        )}
        <DataTable
          fill
          framed={false}
          rows={rows}
          columns={columns}
          filters={filters}
          rowKey={(a) => a.name}
          rowHref={affectedAssetHref}
          searchFields={(a) => [a.name, ...(a.aliases ?? [])]}
          searchPlaceholder={t_i18n("Search asset")}
          defaultSort={{ key: "open", direction: "desc" }}
          defaultPageSize={10}
          exportName="ctem-case-affected-assets"
          urlKey="a_"
          totalAll={total}
          toolbar={
            fixedListed > 0 || apartListed > 0 || data.more_assets > 0 ? (
              <span className="flex items-center gap-3">
                {apartListed > 0 && (
                  <span className="flex shrink-0 items-center gap-1.5">
                    <label className="flex items-center gap-2 whitespace-nowrap">
                      <span>{t_i18n("Show assets not affected")}</span>
                      <Switch
                        checked={showApart}
                        onCheckedChange={setShowApart}
                        aria-label={t_i18n("Show assets not affected")}
                        data-testid="ctem-case-affected-assets-show-apart"
                      />
                    </label>
                    <InfoTip
                      label={t_i18n("Assets not affected")}
                      content={t_i18n(
                        "{count, plural, =0 {No member is set apart} one {# member runs none of the affected products: not counted, not in the ticket} other {# members run none of the affected products: not counted, not in the ticket}}",
                        { count: apartListed },
                      )}
                    />
                  </span>
                )}
                {fixedListed > 0 && (
                  <label className="flex shrink-0 items-center gap-2 whitespace-nowrap">
                    <span>{t_i18n("Show fixed assets")}</span>
                    <Switch
                      checked={showFixed}
                      onCheckedChange={setShowFixed}
                      aria-label={t_i18n("Show fixed assets")}
                      data-testid="ctem-case-affected-assets-show-fixed"
                    />
                  </label>
                )}
                {data.more_assets > 0 && (
                  <InfoTip
                    label={t_i18n("Assets not listed")}
                    content={t_i18n("{count, plural, one {# more asset not listed} other {# more assets not listed}}", { count: data.more_assets })}
                  />
                )}
              </span>
            ) : undefined
          }
          emptyLabel={t_i18n("No asset")}
          rowTestId="ctem-case-affected-asset-row"
        />
      </CardContent>
    </Card>
  );
}
