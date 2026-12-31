// SPDX-License-Identifier: Apache-2.0

/**
 * The cases and the exposure findings of one inventory asset or of one asset group (#5204), and the cases of one
 * primary asset: sections of their pages, each a server-paged table (page, filters, sort, search and count read from
 * the API; the CSV export reads the whole filtered set). An empty section is one line, never an empty table.
 */
import { useSearchParams } from "react-router-dom";
import { DataTable, rowLinesOf, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  CTEM_CASE_STATES,
  CTEM_OPEN_CASE_STATES,
  type CtemCaseSummary,
  type CtemCasesScope,
  type CtemScopedCasesQuery,
  readEveryScopedCase,
  useCtemScopedCases,
} from "@/hooks/api/useCtemCasesApi";
import { findingPath } from "@/hooks/api/useCtemSignalsApi";
import { type AssetFinding, readEveryAssetFinding, useAssetFindings } from "@/hooks/api/useInventoryApi";
import { useFormatter } from "@/i18n";
import { type DataTableDefaults, type DataTableState, readTableState, sameFilterValues } from "@/lib/data-table-state";
import { AssetSection } from "./AssetOverview";
import { CHECK_RESULT_LABEL } from "./case-asset-rows";
import { CASE_STATE_LABEL, CasePriorityChip, CaseStateChip } from "./cases-shared";
import { severityLabelKey } from "./ctem-viz";
import { findingSoftwareColumn } from "./finding-software";
import { findingStateColumn, findingStateFilter } from "./finding-state";
import { findingCaption, findingValue } from "./finding-value";
import { sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";

/** Both tables open at 25 rows, the platform's page size; the picker changes it. */
const PAGE_SIZE = 25;

/** The finding kinds as the page names them. @i18n-keys */
const KIND_LABELS = {
  vulnerability: "Vulnerability",
  misconfiguration: "Misconfiguration",
  code_flaw: "Code flaw",
  secret: "Secret",
  // Its own key: the generic "Exposure" reads 公開範囲 (asset exposure) in ja, a finding kind reads 露出 (UX r1 B3 on #5217).
  exposure: "Exposure (finding kind)",
} as const satisfies Record<string, string>;

const labelOf = (table: Record<string, string>, value: string) => table[value] ?? value;

/** Both tables open on what is left to do (#7307): a filter the reader sees and can remove. */
const CASES_DEFAULTS = {
  sort: null,
  pageSize: PAGE_SIZE,
  filters: { status: [...CTEM_OPEN_CASE_STATES] as string[] },
} satisfies DataTableDefaults;
const FINDINGS_DEFAULTS = { sort: null, pageSize: PAGE_SIZE, filters: { state: ["open"] as string[] } } satisfies DataTableDefaults;

/**
 * Each table keeps its state in the URL under its own prefix, on every page that draws it: a filter the reader cleared
 * stays cleared after Back, a reload or on a shared link (#7307).
 */
const CASES_URL_KEY = "oc_";
const FINDINGS_URL_KEY = "of_";

/** The table's columns to the sort keys of the Cases list. */
const CASE_SORTS: Record<string, string> = { title: "fix", state: "state", priority: "priority", due: "due" };

/** The severities a finding carries, most severe first (the filter's order, as on a source's findings table). */
const SEVERITIES = ["critical", "high", "medium", "low"] as const;

/** The result of a check that settles nothing, beside the ones of the case's asset table. @i18n-keys */
const UNSETTLED_LABEL = { inconclusive: "Inconclusive" } as const satisfies Record<string, string>;

/**
 * Why a case none of whose issues names the asset is listed (#7472): a check of the case ran on it, with its result, so
 * a passed check never reads as an exposure. The result comes before the name: a long name is what gets cut. A check of
 * the whole case that failed without naming the asset says so in its own sentence, never as a failure on the asset. Null
 * on a case an issue names it on.
 */
function listedByCheck(t_i18n: ReturnType<typeof useFormatter>["t_i18n"], c: CtemCaseSummary): string | null {
  const check = c.listed_by_check;
  if (!check) return null;
  if (check.result === "pending") return t_i18n("Check pending on {asset}", { asset: check.asset });
  if (check.result === "unnamed") return t_i18n("Check of the whole case failed, {asset} not named", { asset: check.asset });
  const labels: Record<string, string> = { ...CHECK_RESULT_LABEL, ...UNSETTLED_LABEL };
  return t_i18n("Check result: {result}, on {asset}", { asset: check.asset, result: t_i18n(labelOf(labels, check.result)) });
}

/** Whether the filter `key` still holds the values its table opens with. */
const opensOn = (state: DataTableState, defaults: DataTableDefaults, key: string) =>
  sameFilterValues(state.filters[key] ?? [], defaults.filters?.[key] ?? []);

/**
 * The cases on one asset, on any asset of one group (by id), or reaching one primary asset (by name), each case once.
 * It opens on the open statuses, as the Cases page does; the State filter reaches the accepted, mitigated and resolved
 * ones (#7307).
 */
export function ScopedCasesSection({
  scope,
  emptyLabel,
  id = "asset-cases",
  exportName = "ctem-asset-cases",
  rowTestId = "ctem-asset-case-row",
}: {
  scope: CtemCasesScope;
  /** Nothing open on it: the section's one line when it has no case, the table's sentence when only closed ones. */
  emptyLabel: string;
  id?: string;
  exportName?: string;
  rowTestId?: string;
}) {
  const { t_i18n, intl } = useFormatter();
  const [params] = useSearchParams();
  const state = readTableState(params, CASES_URL_KEY, CASES_DEFAULTS);
  const sortKey = state.sort ? CASE_SORTS[state.sort.key] : undefined;
  const query: CtemScopedCasesQuery = {
    q: state.search,
    states: state.filters.status ?? [],
    sort: state.sort && sortKey ? { key: sortKey, direction: state.sort.direction } : null,
  };
  const cases = useCtemScopedCases(scope, query, { offset: state.page * state.pageSize, limit: state.pageSize });
  const total = cases.data?.total;
  const counts = cases.data?.facet_counts?.status;
  // The counts by status ignore the status filter: their sum is 0 only when there is no case to show at all.
  const all = Object.values(counts ?? {}).reduce((sum, n) => sum + n, 0);
  const searched = state.search.trim() !== "";
  const date = (value: string | null) => (value ? intl.formatDate(value, { dateStyle: "medium" }) : "");
  const rows = cases.data?.cases ?? [];
  const columns: DataTableColumn<CtemCaseSummary>[] = [
    {
      key: "title",
      header: "Case",
      cell: (c) => {
        const why = listedByCheck(t_i18n, c);
        return (
          <div className="min-w-0">
            <TruncatedText text={c.title} className="max-w-[24rem] font-medium" />
            {why && <TruncatedText text={why} className="content-caption max-w-[24rem] text-default-secondary" />}
          </div>
        );
      },
      csv: (c) => c.title,
      sortValue: (c) => c.title.toLowerCase(),
    },
    { key: "state", header: "State", cell: (c) => <CaseStateChip state={c.state} />, csv: (c) => c.state, sortValue: (c) => c.state },
    { key: "priority", header: "Priority", cell: (c) => <CasePriorityChip priority={c.priority} />, csv: (c) => c.priority, sortValue: (c) => c.priority },
    { key: "due", header: "Due", cell: (c) => date(c.due_at), csv: (c) => c.due_at, sortValue: (c) => c.due_at, hideable: true },
  ];
  return (
    <AssetSection
      id={id}
      // Never "Open cases": the filter can list the closed ones, and its chip says which statuses are shown.
      title={t_i18n("Cases")}
      count={total}
      empty={!!cases.data && !cases.isPlaceholderData && !searched && all === 0}
      emptyLabel={emptyLabel}
    >
      <DataTable<CtemCaseSummary>
        rows={rows}
        rowLines={rowLinesOf(rows, (c) => listedByCheck(t_i18n, c) !== null)}
        columns={columns}
        rowKey={(c) => c.id}
        rowHref={(c) => `/ctem/cases/${c.id}`}
        server={{ total: total ?? 0 }}
        totalAll={all}
        urlKey={CASES_URL_KEY}
        defaultFilters={CASES_DEFAULTS.filters}
        defaultPageSize={CASES_DEFAULTS.pageSize}
        searchPlaceholder={t_i18n("Search fix, product or version")}
        filtersInPill
        filters={[
          {
            key: "status",
            // The name of the column it filters.
            label: "State",
            options: CTEM_CASE_STATES.map((value) => ({ value, label: t_i18n(CASE_STATE_LABEL[value]) })),
            // Ordinal scale: the lifecycle order, new to accepted risk, as on the Cases page.
            ordered: true,
          },
        ]}
        facetCounts={counts ? { status: counts } : {}}
        exportName={exportName}
        exportRows={() => readEveryScopedCase(scope, query)}
        isLoading={!cases.data && !cases.isError}
        isError={cases.isError}
        onRetry={() => void cases.refetch()}
        emptyLabel={emptyLabel}
        noResultsLabel={!searched && opensOn(state, CASES_DEFAULTS, "status") ? emptyLabel : t_i18n("No case matches these filters")}
        rowTestId={rowTestId}
      />
    </AssetSection>
  );
}

/** The exposure findings of one inventory asset or of every asset of one group: the open ones first (#7307), newest sighting first. */
export function ScopedFindingsSection({
  scope,
  id,
  emptyLabel,
}: {
  scope: "assets" | "asset-groups";
  id: string | undefined;
  emptyLabel: string;
}) {
  const { t_i18n } = useFormatter();
  const [params] = useSearchParams();
  const state = readTableState(params, FINDINGS_URL_KEY, FINDINGS_DEFAULTS);
  const kinds = state.filters.kind ?? [];
  const severities = state.filters.severity ?? [];
  const query = { q: state.search, sort: state.sort?.key, order: state.sort?.direction, state: state.filters.state ?? [], kind: kinds, severity: severities };
  const findings = useAssetFindings(scope, id, { ...query, offset: state.page * state.pageSize, limit: state.pageSize });
  const counts = findings.data?.counts;
  // The counts by state ignore the state filter: their sum is 0 only when there is no finding to show at all.
  const all = Object.values(counts ?? {}).reduce((sum, n) => sum + n, 0);
  const narrowed = state.search.trim() !== "" || kinds.length > 0 || severities.length > 0;
  const columns: DataTableColumn<AssetFinding>[] = [
    {
      key: "finding",
      header: "Finding",
      cell: (f) => (
        // #5242: the finding's own value as the bold line; its title under it only when it says more.
        <div className="min-w-0">
          <TruncatedText text={findingValue(f)} className="font-medium" />
          {findingCaption(f) && (
            <TruncatedText text={findingCaption(f)} className="content-caption text-default-secondary" />
          )}
        </div>
      ),
      csv: (f) => findingValue(f),
      sortValue: (f) => findingValue(f).toLowerCase(),
      // The Finding column takes the width the others leave and cuts with its ellipsis; every other column keeps its
      // cells on one line (Kind and State never break mid-word in ja or wrap in fr; UX r1 B1 and B2 on #5217).
      fill: true,
      // Its floor holds a whole CVE (the version lives in Software): a long software name shrinks the Software column
      // first, never the finding, and the table fits its 810 px card at 1080 in every language (UX r1 B1 on #5299).
      className: "min-w-[9.5rem]",
      headerClassName: "min-w-[9.5rem]",
    },
    findingSoftwareColumn<AssetFinding>(),
    findingStateColumn<AssetFinding>(t_i18n),
    ...(scope === "asset-groups"
      ? [
          {
            key: "asset",
            header: "Asset",
            cell: (f: AssetFinding) => <TruncatedText text={f.asset_name} className="max-w-[12rem]" />,
            csv: (f: AssetFinding) => f.asset_name,
          } satisfies DataTableColumn<AssetFinding>,
        ]
      : []),
    {
      key: "kind",
      header: "Kind",
      cell: (f) => <span className="whitespace-nowrap [word-break:keep-all]">{t_i18n(labelOf(KIND_LABELS, f.kind))}</span>,
      csv: (f) => f.kind,
      sortValue: (f) => f.kind,
      // Kind is drawn on both tables, as on the asset page; the Finding fill column gives way (UX r2 B1 on #5217).
      // On an asset group the Asset column joins Software, so Kind steps aside in the 810 px card at 1080, one click
      // away in Columns, instead of scrolling the table sideways (es 883/810 measured on #5299).
      ...(scope === "asset-groups" ? { hideable: true, hideBelow: "6xl" as const } : {}),
    },
    {
      key: "severity",
      header: "Severity",
      cell: (f) => t_i18n(severityLabelKey(f.severity)),
      csv: (f) => f.severity ?? "",
      sortValue: (f) => f.severity ?? "",
    },
    {
      key: "source",
      header: "Source",
      cell: (f) => (
        <span className="inline-flex items-center gap-1.5">
          <SourceLogo source={f.source_provider} />
          {sourceLabel(t_i18n, f.source_provider)}
        </span>
      ),
      csv: (f) => f.source_provider,
      sortValue: (f) => f.source_provider,
      hideable: true,
      // Secondary columns step aside in a narrow card (the 810 px card at 1080) instead of scrolling the table sideways.
      hideBelow: "6xl",
    },
    {
      key: "first_seen",
      header: "First seen",
      cell: (f) => <DateTimeCell value={f.first_seen_at} />,
      csv: (f) => f.first_seen_at,
      sortValue: (f) => f.first_seen_at,
      hideable: true,
      hideBelow: "6xl",
    },
    // The short column header (fr "Dernière vue", es "Última vez"): the sentence of "Last seen" pushed the table past
    // its card at 1080 once Software joined it (#5299).
    { key: "last_seen", header: "Last seen (column)", cell: (f) => <DateTimeCell value={f.last_seen_at} />, csv: (f) => f.last_seen_at, sortValue: (f) => f.last_seen_at },
  ];
  return (
    <AssetSection
      id="asset-findings"
      title={t_i18n("Findings")}
      // The heading counts what the table lists; the toolbar says it out of every state ("3 of 6").
      count={findings.data?.total}
      empty={!!findings.data && !findings.isPlaceholderData && !narrowed && all === 0}
      emptyLabel={emptyLabel}
    >
      <DataTable<AssetFinding>
        rows={findings.data?.items ?? []}
        columns={columns}
        rowKey={(f) => f.id}
        rowHref={(f) => findingPath(f.id)}
        server={{ total: findings.data?.total ?? 0 }}
        totalAll={all}
        urlKey={FINDINGS_URL_KEY}
        defaultFilters={FINDINGS_DEFAULTS.filters}
        defaultPageSize={FINDINGS_DEFAULTS.pageSize}
        searchPlaceholder={t_i18n("Search findings")}
        filtersInPill
        filters={[
          findingStateFilter<AssetFinding>(t_i18n),
          // The same Kind and Severity filters as every CTEM findings table (#5284).
          { key: "kind", label: "Kind", options: Object.entries(KIND_LABELS).map(([value, label]) => ({ value, label: t_i18n(label) })) },
          { key: "severity", label: "Severity", options: SEVERITIES.map((value) => ({ value, label: t_i18n(severityLabelKey(value)) })), ordered: true },
        ]}
        facetCounts={counts ? { state: { ...counts } } : {}}
        exportName={scope === "asset-groups" ? "ctem-asset-group-findings" : "ctem-asset-findings"}
        exportRows={() => (id ? readEveryAssetFinding(scope, id, query) : Promise.resolve([]))}
        isLoading={!findings.data && !findings.isError}
        isError={findings.isError}
        onRetry={() => void findings.refetch()}
        emptyLabel={emptyLabel}
        noResultsLabel={!narrowed && opensOn(state, FINDINGS_DEFAULTS, "state") ? t_i18n("No open finding.") : t_i18n("No finding matches these filters")}
        rowTestId="ctem-asset-finding-row"
      />
    </AssetSection>
  );
}
