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
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import { SourceMark, VERSION_STATUS_LABEL, VERSION_STATUS_RANK, versionSourceName } from "./CaseRunningVersions";
import { INVENTORY_PATH } from "./inventory";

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

/**
 * Status steps aside below a 896 px card (the case page at 1080), back from the Columns pill:
 * every row keeps one height and the table never scrolls sideways (design standards s.3, UX r1
 * B2 on #1324). Sources stay: as 16 px marks they take about 60 px (UX r2 B1 on #1324). Status
 * is cut on one line with a tooltip.
 */
const SECONDARY_HIDE_BELOW = "4xl" as const;

/**
 * Asset and Running version from the same 4xl (896 px) table width: drawn whole on one line from
 * it (the paired half and the stacked card at 1728 and wider, UX r1 B2 on #2758), cut on one line
 * with the design-system tooltip below it (the stacked card at 1080), so a long FQDN or version
 * never scrolls the table sideways (UX r2 B4 on #2758). The DataTable box is the container.
 * A case paired with Running versions is never capped: pairVersionsAndAssets already bounds its
 * names and versions to what a 708 px half draws whole, so they also fit the stacked card.
 * Whole class names, so Tailwind sees them.
 */
const ASSET_NAME_CAP = "max-w-[14rem] @4xl:max-w-none";
const RUNNING_VERSION_CAP = "max-w-[10rem] @4xl:max-w-none";

/** The width rule of the Asset and Running version cells: none when paired, the 4xl cap otherwise. */
export function affectedAssetCaps(paired: boolean): { asset: string; version: string } {
  return paired
    ? { asset: "whitespace-nowrap", version: "whitespace-nowrap" }
    : { asset: ASSET_NAME_CAP, version: RUNNING_VERSION_CAP };
}

const STATUS_RANK: Record<NonNullable<CtemCaseAffectedAsset["status"]>, number> = VERSION_STATUS_RANK;

/**
 * The version cell of an asset: its versions, "Unknown" for an unknown one, "Product not seen on this asset" when the
 * inventory holds the asset but reads no version of the case's product on it, and "Not in the inventory" only when no
 * inventory asset has that name (#4039).
 */
function assetVersionText(asset: CtemCaseAffectedAsset, t: (s: string) => string): string {
  if (!asset.in_inventory) return t("Not in the inventory");
  if (!productRead(asset)) return t("Product not seen on this asset");
  return (asset.versions ?? []).map((v) => (v === "unknown" ? t("Unknown") : v)).join(", ");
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

/** The assets a table shows: every one, or without those the inventory reads on the fix (#3885). */
export function shownAssets(assets: CtemCaseAffectedAsset[], showFixed: boolean): CtemCaseAffectedAsset[] {
  return showFixed ? assets : assets.filter((a) => a.status !== "fixed");
}

export function CaseAffectedAssets({ data, paired = false }: { data: CtemCaseAffectedAssets | undefined; paired?: boolean }) {
  const { t_i18n, intl } = useFormatter();
  /** The other names of a row's inventory asset, one line under its name (#4295), joined the locale's way (ja 、). */
  const aliasText = (asset: CtemCaseAffectedAsset): string => intl.formatList(asset.aliases ?? [], { type: "unit" });
  // The switch lives in the URL under the table's prefix, so a reload or a shared link keeps it (UX r1 B1 on #3902).
  const [searchParams, setSearchParams] = useSearchParams();
  const showFixed = searchParams.get(SHOW_FIXED_PARAM) === "1";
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
  const withStatus = fromInventory && data.assets.some((a) => a.status);
  const withReading = fromInventory && data.assets.some((a) => a.version_reading);
  // Only a case whose API counts the fixed assets hides them (a patch case); every other case lists them all.
  const fixedListed = data.fixed_count != null ? data.assets.filter((a) => a.status === "fixed").length : 0;
  const rows = shownAssets(data.assets, showFixed || fixedListed === 0);
  const total = showFixed || fixedListed === 0 ? data.asset_count : (data.exposed_count ?? data.asset_count);
  const readingText = (a: CtemCaseAffectedAsset) =>
    a.version_reading
      ? t_i18n("Version source: {source}, synced {date}", {
          source: a.version_reading.sources.map((s) => t_i18n(versionSourceName(s))).join(", "),
          date: intl.formatDate(a.version_reading.synced_at, { dateStyle: "medium" }),
        })
      : "";

  const columns: DataTableColumn<CtemCaseAffectedAsset>[] = [
    {
      key: "name",
      header: "Asset",
      // Whole from a 4xl table, cut with a tooltip below it: the trailing Sources column takes only the width left over.
      cell: (a) =>
        a.aliases?.length ? (
          <span className="flex min-w-[10rem] flex-col">
            <TruncatedText text={a.name} className={assetCap} />
            {/* #4295: the other names of this one inventory asset, never a second row. The w-0 min-w-full wrapper
                takes the column width instead of giving it: a long alias line cuts with its tooltip, and the 10rem floor of the
                cell keeps a short one whole when the asset name is shorter than the line. */}
            <span data-testid="ctem-case-affected-asset-aliases" className="block w-0 min-w-full">
              <TruncatedText
                text={t_i18n("Also named {names}", { names: aliasText(a) })}
                className={cn(assetCap, "text-default-secondary")}
              />
            </span>
          </span>
        ) : (
          <TruncatedText text={a.name} className={assetCap} />
        ),
      sortValue: (a) => a.name.toLowerCase(),
      csv: (a) => a.name,
    },
    {
      key: "aliases",
      header: "Other names",
      cell: (a) => aliasText(a),
      csv: (a) => (a.aliases ?? []).join("; "),
      // CSV only: the names are drawn under the asset name (#4295).
      exportOnly: true,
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
      cell: (a) => (a.kev ? t_i18n("Yes") : t_i18n("No")),
      sortValue: (a) => (a.kev ? 1 : 0),
      csv: (a) => (a.kev ? "yes" : "no"),
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "cvss",
      header: "Max CVSS",
      align: "right",
      cell: (a) => (a.max_cvss == null ? null : formatCount(intl.locale, a.max_cvss)),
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
                    a.status ? <TruncatedText text={t_i18n(STATUS_LABEL[a.status])} className="max-w-[12rem]" /> : null,
                  sortValue: (a: CtemCaseAffectedAsset) => (a.status ? STATUS_RANK[a.status] : 9),
                  csv: (a: CtemCaseAffectedAsset) => a.status ?? "",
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
                  // The newest inventory reading wins (#3885 point 3): its date, its source and date in the tooltip.
                  cell: (a: CtemCaseAffectedAsset) =>
                    a.version_reading ? (
                      <SyncedDate text={intl.formatDate(a.version_reading.synced_at, { dateStyle: "medium" })} tip={readingText(a)} />
                    ) : null,
                  sortValue: (a: CtemCaseAffectedAsset) => a.version_reading?.synced_at ?? "",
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
              <span className="flex items-center gap-1.5">
                {(a.sources ?? []).map((s) => (
                  <SourceMark key={s} source={s} />
                ))}
              </span>
            ),
            csv: (a: CtemCaseAffectedAsset) => (a.sources ?? []).map(versionSourceName).join("; "),
            hideable: true,
            // The last column takes the free width; the others stay on one line beside it (#2750, #4188).
            fill: true,
          } satisfies DataTableColumn<CtemCaseAffectedAsset>,
        ]
      : []),
  ];

  const filters: DataTableFilter<CtemCaseAffectedAsset>[] = [
    {
      key: "kev",
      label: "KEV",
      values: (a) => [a.kev ? "yes" : "no"],
      options: [
        { value: "yes", label: t_i18n("Yes") },
        { value: "no", label: t_i18n("No") },
      ],
    },
    ...(withStatus
      ? [
          {
            key: "status",
            label: "Status",
            values: (a: CtemCaseAffectedAsset) => [a.status],
            // While fixed assets are hidden, the Status filter does not offer them (UX r1 A3 on #3902).
            options: (Object.keys(STATUS_LABEL) as (keyof typeof STATUS_LABEL)[])
              .filter((s) => s !== "fixed" || showFixed || fixedListed === 0)
              // Offered only when a row has it: a case with no vulnerable range never says it (#4360).
              .filter((s) => s !== "not_affected" || data.assets.some((a) => a.status === "not_affected"))
              .map((s) => ({ value: s, label: t_i18n(STATUS_LABEL[s]) })),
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
            {t_i18n("Version source: none yet")}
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
            fixedListed > 0 || data.more_assets > 0 ? (
              <span className="flex items-center gap-3">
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
