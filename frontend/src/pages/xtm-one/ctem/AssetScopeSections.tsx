// SPDX-License-Identifier: Apache-2.0

/**
 * The open cases and the exposure findings of one inventory asset or of one asset group (#5204): two sections of
 * the asset page and the asset group page, each a server-paged table (page, sort, search and count read from the
 * API; the CSV export reads the whole filtered set). An empty section is one line, never an empty table.
 */
import { useState } from "react";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { TruncatedText } from "@/components/ui/truncated-text";
import { type CtemCaseSummary, type CtemCasesScope, readEveryScopedCase, useCtemCasesForAsset } from "@/hooks/api/useCtemCasesApi";
import { type AssetFinding, readEveryAssetFinding, useAssetFindings } from "@/hooks/api/useInventoryApi";
import { useFormatter } from "@/i18n";
import type { DataTableState } from "@/lib/data-table-state";
import { AssetSection } from "./AssetOverview";
import { CasePriorityChip, CaseStateChip } from "./cases-shared";
import { severityLabelKey } from "./ctem-viz";
import { FindingDetailDialog } from "./FindingDetailDialog";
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

interface TablePage {
  index: number;
  size: number;
  search: string;
  sort?: string;
  order?: "asc" | "desc";
  states: string[];
  kinds: string[];
  severities: string[];
}

const FIRST_PAGE: TablePage = { index: 0, size: PAGE_SIZE, search: "", states: [], kinds: [], severities: [] };

/** The severities a finding carries, most severe first (the filter's order, as on a source's findings table). */
const SEVERITIES = ["critical", "high", "medium", "low"] as const;

function pageOf(state: DataTableState): TablePage {
  return {
    index: state.page,
    size: state.pageSize,
    search: state.search,
    sort: state.sort?.key,
    order: state.sort?.direction,
    states: [...(state.filters.state ?? [])],
    kinds: [...(state.filters.kind ?? [])],
    severities: [...(state.filters.severity ?? [])],
  };
}

/** The open cases on one asset (by name) or on any asset of one group (by id), each case once. */
export function ScopedOpenCasesSection({ scope, emptyLabel }: { scope: CtemCasesScope; emptyLabel: string }) {
  const { t_i18n, intl } = useFormatter();
  const [page, setPage] = useState<TablePage>(FIRST_PAGE);
  const cases = useCtemCasesForAsset(scope, {
    offset: page.index * page.size,
    limit: page.size,
    q: page.search,
    sort: page.sort,
    order: page.order,
  });
  const total = cases.data?.total ?? cases.data?.cases.length ?? 0;
  const narrowed = page.search.trim() !== "";
  const date = (value: string | null) => (value ? intl.formatDate(value, { dateStyle: "medium" }) : "");
  const columns: DataTableColumn<CtemCaseSummary>[] = [
    {
      key: "title",
      header: "Case",
      cell: (c) => <TruncatedText text={c.title} className="max-w-[24rem] font-medium" />,
      csv: (c) => c.title,
      sortValue: (c) => c.title.toLowerCase(),
    },
    { key: "state", header: "State", cell: (c) => <CaseStateChip state={c.state} />, csv: (c) => c.state, sortValue: (c) => c.state },
    { key: "priority", header: "Priority", cell: (c) => <CasePriorityChip priority={c.priority} />, csv: (c) => c.priority, sortValue: (c) => c.priority },
    { key: "due", header: "Due", cell: (c) => date(c.due_at), csv: (c) => c.due_at, sortValue: (c) => c.due_at, hideable: true },
  ];
  return (
    <AssetSection
      id="asset-cases"
      title={t_i18n("Open cases")}
      count={total}
      empty={!cases.isLoading && !cases.isError && !narrowed && total === 0}
      emptyLabel={emptyLabel}
    >
      <DataTable<CtemCaseSummary>
        rows={cases.data?.cases ?? []}
        columns={columns}
        rowKey={(c) => c.id}
        rowHref={(c) => `/ctem/cases/${c.id}`}
        server={{ total }}
        onStateChange={(state) => setPage(pageOf(state))}
        defaultPageSize={PAGE_SIZE}
        searchPlaceholder={t_i18n("Search cases by title")}
        noFilters="The open cases of one asset or one asset group: searched, sorted and paged on the server."
        exportName="ctem-asset-cases"
        exportRows={() => readEveryScopedCase(scope, { q: page.search, sort: page.sort, order: page.order })}
        isLoading={cases.isLoading && !cases.data}
        isError={cases.isError}
        onRetry={() => void cases.refetch()}
        emptyLabel={emptyLabel}
        noResultsLabel={t_i18n("No case matches this search")}
        rowTestId="ctem-asset-case-row"
      />
    </AssetSection>
  );
}

/** The exposure findings of one inventory asset or of every asset of one group: open first, newest sighting first. */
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
  const [page, setPage] = useState<TablePage>(FIRST_PAGE);
  // #5293: a click on the whole row opens the finding with every field it carries.
  const [opened, setOpened] = useState<AssetFinding | null>(null);
  const query = { q: page.search, sort: page.sort, order: page.order, state: page.states };
  const query = { q: page.search, sort: page.sort, order: page.order, state: page.states, kind: page.kinds, severity: page.severities };
  const findings = useAssetFindings(scope, id, { ...query, offset: page.index * page.size, limit: page.size });
  const counts = findings.data?.counts;
  const all = (counts?.open ?? 0) + (counts?.fixed ?? 0);
  const narrowed = page.search.trim() !== "" || page.states.length > 0 || page.kinds.length > 0 || page.severities.length > 0;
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
      count={all}
      empty={!findings.isLoading && !findings.isError && !narrowed && all === 0}
      emptyLabel={emptyLabel}
    >
      <DataTable<AssetFinding>
        rows={findings.data?.items ?? []}
        columns={columns}
        rowKey={(f) => f.id}
        onRowClick={setOpened}
        server={{ total: findings.data?.total ?? 0 }}
        onStateChange={(state) => setPage(pageOf(state))}
        defaultPageSize={PAGE_SIZE}
        searchPlaceholder={t_i18n("Search findings")}
        filters={[
          findingStateFilter<AssetFinding>(t_i18n),
          // The same Kind and Severity filters as every CTEM findings table (#5284).
          { key: "kind", label: "Kind", options: Object.entries(KIND_LABELS).map(([value, label]) => ({ value, label: t_i18n(label) })) },
          { key: "severity", label: "Severity", options: SEVERITIES.map((value) => ({ value, label: t_i18n(severityLabelKey(value)) })), ordered: true },
        ]}
        facetCounts={counts ? { state: { open: counts.open, fixed: counts.fixed } } : undefined}
        exportName={scope === "asset-groups" ? "ctem-asset-group-findings" : "ctem-asset-findings"}
        exportRows={() => (id ? readEveryAssetFinding(scope, id, query) : Promise.resolve([]))}
        isLoading={findings.isLoading && !findings.data}
        isError={findings.isError}
        onRetry={() => void findings.refetch()}
        emptyLabel={emptyLabel}
        noResultsLabel={t_i18n("No finding matches these filters")}
        rowTestId="ctem-asset-finding-row"
      />
      <FindingDetailDialog finding={opened} onClose={() => setOpened(null)} />
    </AssetSection>
  );
}
