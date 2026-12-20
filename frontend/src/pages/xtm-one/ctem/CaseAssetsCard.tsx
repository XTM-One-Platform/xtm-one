// SPDX-License-Identifier: Apache-2.0

/**
 * The one asset table of a case page (#6307): one row per asset of the case, from the case read's `asset_table`
 * (`GET /ctem-cases/{id}`), never a second request. It replaces the Issues, Findings, Affected assets and "Named in
 * evidence, not in inventory" sections, which showed the same assets four times and could contradict each other.
 *
 * Each row: the asset, the version it runs, the fixed version, its live state at each source (Open, Fixed, or Not read,
 * with the source's mark), when a source last saw it, and severity, CVSS, EPSS and KEV. An asset no affected product
 * runs on is behind "Show assets not affected". Signals that named a device only by an id get one notice line above the
 * table, and each source the read could not reach gets a line too: a missing source is said, never a silent fallback.
 */
import { Icon } from "@filigran/design-system";
import { useSearchParams } from "react-router-dom";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { InfoTip } from "@/components/ui/info-tip";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { Switch } from "@/components/ui/switch";
import { type HotTone, ToneBadge } from "@/components/ui/tone-badge";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseAssetRow, CtemCaseAssetSource, CtemCaseAssetSourceState, CtemCaseAssetTable } from "@/hooks/api/useCtemCasesApi";
import { SOURCE_STATE_LABEL, SOURCE_STATE_RANK, rowState, shownAssetRows } from "./case-asset-rows";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { formatPercent } from "@/lib/number-format";
import { signalProviderName } from "@/lib/signal-provider-name";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { cvssCellText } from "./case-cvss-line";
import { severityLabelKey } from "./ctem-viz";
import { INVENTORY_PATH } from "./inventory";
import { SourceLogo } from "./inventory-icons";

/** The URL key of the "Show assets not affected" switch, under the table's prefix. */
const SHOW_NOT_AFFECTED_PARAM = "at_apart";

const SOURCE_STATE_TONE: Record<CtemCaseAssetSourceState, HotTone> = { open: "orange", fixed: "green", unread: "neutral" };

/** The version states of a row, the words of the Running versions card. @i18n-keys */
const VERSION_STATUS_LABEL = {
  below_fixed: "Below fix",
  fixed: "Fixed or later",
  not_comparable: "Not comparable",
  not_read: "Not read (source state)",
} as const satisfies Record<NonNullable<CtemCaseAssetRow["version_status"]>, string>;

function assetHref(row: CtemCaseAssetRow): string | undefined {
  return row.in_inventory && row.asset_id ? `${INVENTORY_PATH}/assets/${encodeURIComponent(row.asset_id)}` : undefined;
}

/**
 * A row's state at its sources on one line (UX r1 B1 on #6315): one chip with the worst state and the mark of the first
 * source in that state, "+N" for the other sources, and every source's state and last sighting in the tooltip.
 */
function SourceStatesChip({ row }: { row: CtemCaseAssetRow }) {
  const { t_i18n, intl } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  const worst = rowState(row);
  if (worst === null) return null;
  const lead = [...row.sources].sort((a, b) => SOURCE_STATE_RANK[a.state] - SOURCE_STATE_RANK[b.state])[0];
  const others = row.sources.length - 1;
  const line = (source: CtemCaseAssetSource) => {
    const name = signalProviderName(source.provider, t_i18n);
    const state = t_i18n(SOURCE_STATE_LABEL[source.state]);
    if (source.state === "unread") return t_i18n("{source} could not be read: its state on this asset is unknown", { source: name });
    return source.last_seen
      ? t_i18n("{source}: {state}, last seen {date}", { source: name, state, date: intl.formatDate(source.last_seen, { dateStyle: "medium" }) })
      : t_i18n("{source}: {state}", { source: name, state });
  };
  const lines = row.sources.map(line);
  return (
    <Tip
      content={
        <span className="flex flex-col gap-0.5">
          {lines.map((text, i) => (
            <span key={row.sources[i].provider}>{text}</span>
          ))}
        </span>
      }
    >
      <span
        tabIndex={tabIndex}
        className={`inline-flex shrink-0 items-center gap-1 whitespace-nowrap ${TIP_WRAP_FOCUS_RING}`}
        data-testid="ctem-case-asset-source-state"
        data-source={lead.provider}
        data-state={worst}
        data-sources={row.sources.length}
        aria-label={lines.join("; ")}
      >
        <ToneBadge tone={SOURCE_STATE_TONE[worst]} icon={<SourceLogo source={lead.provider} />}>
          {t_i18n(SOURCE_STATE_LABEL[worst])}
        </ToneBadge>
        {others > 0 && <span className="content-compact text-default-secondary">{t_i18n("+{count}", { count: others })}</span>}
      </span>
    </Tip>
  );
}

export function CaseAssetsCard({ table }: { table: CtemCaseAssetTable }) {
  const { t_i18n, intl } = useFormatter();
  const [searchParams, setSearchParams] = useSearchParams();
  const showNotAffected = searchParams.get(SHOW_NOT_AFFECTED_PARAM) === "1";
  const setShowNotAffected = (on: boolean) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev);
        if (on) params.set(SHOW_NOT_AFFECTED_PARAM, "1");
        else params.delete(SHOW_NOT_AFFECTED_PARAM);
        params.delete("at_page");
        return params;
      },
      { replace: true },
    );
  const rows = shownAssetRows(table, showNotAffected);
  const notAffectedListed = table.rows.filter((r) => !r.affected).length;
  const sourceNames = (r: CtemCaseAssetRow): string => r.sources.map((s) => `${signalProviderName(s.provider, t_i18n)}: ${t_i18n(SOURCE_STATE_LABEL[s.state])}`).join("; ");
  const providerList = (providers: string[]) => formatList(providers.map((p) => signalProviderName(p, t_i18n)), intl.locale);

  const columns: DataTableColumn<CtemCaseAssetRow>[] = [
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
      key: "running",
      header: "Running version",
      cell: (r) => {
        const text = r.running_versions.join(", ");
        return text ? <TruncatedText text={text} className="max-w-[10rem] @4xl:max-w-none" /> : null;
      },
      sortValue: (r) => r.running_versions.join(", "),
      csv: (r) => r.running_versions.join("; "),
      hideable: true,
    },
    {
      key: "fixed",
      header: "Fixed version",
      cell: (r) => (r.fixed_version ? <span className="whitespace-nowrap">{r.fixed_version}</span> : null),
      sortValue: (r) => r.fixed_version ?? "",
      csv: (r) => r.fixed_version ?? "",
      hideable: true,
      // Below 56rem the Status column says whether the fix is reached; the version itself is back from Columns (UX r1 B2 on #6315).
      hideBelow: "4xl",
    },
    {
      key: "version_status",
      header: "Status",
      cell: (r) => (r.version_status ? <span className="whitespace-nowrap">{t_i18n(VERSION_STATUS_LABEL[r.version_status])}</span> : null),
      sortValue: (r) => r.version_status ?? "",
      csv: (r) => r.version_status ?? "",
      hideable: true,
      exportOnly: !table.rows.some((r) => r.version_status),
    },
    {
      key: "sources",
      header: "State at source",
      cell: (r) => <SourceStatesChip row={r} />,
      sortValue: (r) => {
        const state = rowState(r);
        return state === null ? 9 : SOURCE_STATE_RANK[state];
      },
      csv: (r) => sourceNames(r),
    },
    {
      key: "last_seen",
      header: "Last seen",
      cell: (r) => (r.last_seen ? <DateTimeCell value={r.last_seen} /> : null),
      sortValue: (r) => r.last_seen ?? "",
      csv: (r) => r.last_seen ?? "",
      firstSort: "desc",
      hideable: true,
      // At 1080 the card is under 56rem: Last seen and Severity step aside (back from Columns) so the table never scrolls sideways.
      hideBelow: "4xl",
    },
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
      cell: (r) => (r.kev ? t_i18n("Yes") : t_i18n("No")),
      sortValue: (r) => (r.kev ? 1 : 0),
      csv: (r) => (r.kev ? "yes" : "no"),
      firstSort: "desc",
      hideable: true,
    },
  ];

  // Typed filters, as on the Running versions table beside it (UX r1 B4 on #6315): the state at any source, the source,
  // and the version status when a row carries one.
  const providers = [...new Set(table.rows.flatMap((r) => r.sources.map((s) => s.provider)))];
  const filters: DataTableFilter<CtemCaseAssetRow>[] = [
    // No pill for a dimension no row carries: a case read before any source state has neither (lab seed, UX r2 self-check).
    ...(providers.length > 0
      ? [
          {
            key: "state",
            label: "State at source",
            values: (r: CtemCaseAssetRow) => r.sources.map((s) => s.state),
            // Ordinal: Open, then Not read, then Fixed, the order the column sorts.
            ordered: true,
            options: (Object.keys(SOURCE_STATE_RANK) as CtemCaseAssetSourceState[])
              .sort((a, b) => SOURCE_STATE_RANK[a] - SOURCE_STATE_RANK[b])
              .map((s) => ({ value: s, label: t_i18n(SOURCE_STATE_LABEL[s]) })),
          } satisfies DataTableFilter<CtemCaseAssetRow>,
          {
            key: "source",
            label: "Source",
            values: (r: CtemCaseAssetRow) => r.sources.map((s) => s.provider),
            options: providers.map((p) => ({ value: p, label: signalProviderName(p, t_i18n), icon: <SourceLogo source={p} /> })),
          } satisfies DataTableFilter<CtemCaseAssetRow>,
        ]
      : []),
    ...(table.rows.some((r) => r.version_status)
      ? [
          {
            key: "status",
            label: "Status",
            values: (r: CtemCaseAssetRow) => [r.version_status],
            options: (Object.keys(VERSION_STATUS_LABEL) as (keyof typeof VERSION_STATUS_LABEL)[]).map((s) => ({ value: s, label: t_i18n(VERSION_STATUS_LABEL[s]) })),
          } satisfies DataTableFilter<CtemCaseAssetRow>,
        ]
      : []),
  ];

  return (
    <Card data-testid="ctem-case-asset-table" className="flex flex-col">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.affected_assets}>{t_i18n("Assets (case asset table)")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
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
            {t_i18n("{source} could not be read: its rows say Not read", { source: signalProviderName(provider, t_i18n) })}
          </p>
        ))}
        <DataTable
          fill
          framed={false}
          rows={rows}
          columns={columns}
          filters={filters}
          rowKey={(r) => r.key}
          rowHref={assetHref}
          searchFields={(r) => [r.name, ...r.running_versions]}
          searchPlaceholder={t_i18n("Search asset")}
          defaultSort={{ key: "sources", direction: "asc" }}
          defaultPageSize={10}
          exportName="ctem-case-assets"
          urlKey="at_"
          totalAll={rows.length + table.more}
          toolbar={
            notAffectedListed > 0 || table.more > 0 ? (
              <span className="flex items-center gap-3">
                {notAffectedListed > 0 && (
                  <label className="flex shrink-0 items-center gap-2 whitespace-nowrap">
                    <span>{t_i18n("Show assets not affected (case asset table)")}</span>
                    <Switch
                      checked={showNotAffected}
                      onCheckedChange={setShowNotAffected}
                      aria-label={t_i18n("Show assets not affected (case asset table)")}
                      data-testid="ctem-case-asset-table-show-not-affected"
                    />
                  </label>
                )}
                {table.more > 0 && (
                  <InfoTip
                    label={t_i18n("Assets not listed")}
                    content={t_i18n("{count, plural, one {# more asset not listed} other {# more assets not listed}}", { count: table.more })}
                  />
                )}
              </span>
            ) : undefined
          }
          emptyLabel={t_i18n("No asset")}
          rowTestId="ctem-case-asset-row"
        />
      </CardContent>
    </Card>
  );
}
