// SPDX-License-Identifier: Apache-2.0

/**
 * The findings one signal source produced (#5213), the last section of its page: what the source actually read,
 * one row per finding, paged, sorted and filtered on the server (`GET /exposure-findings/by-source`), so a source of
 * thousands of findings stays one bounded read. Export reads every match, never the page alone.
 *
 * Shown by default: the finding, its type, its trigger path, its severity, its asset, the case it joined (with the
 * case state) and its last sighting, newest first. Behind Columns: the CVE or indicator key, its state at the source
 * and its first sighting. A column empty on every row of the page is left out (no empty column on screen).
 */
import { Link, useSearchParams } from "react-router-dom";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { TruncatedText } from "@/components/ui/truncated-text";
import { api } from "@/lib/api";
import type { CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import {
  exposureSourceFindingsUrl,
  useExposureSourceFindings,
  type ExposureFindingRow,
  type ExposureSourceFindingsQuery,
} from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { readTableState, storedPageSize } from "@/lib/data-table-state";
import { caseDetailPath } from "../cases-kanban";
import { CASE_STATE_LABEL, CaseStateChip } from "../cases-shared";
import { severityLabelKey } from "../ctem-viz";
import { nonEmptyColumns } from "./exposure-findings-table";
import { FINDING_KIND_LABEL, findingKindLabel } from "./signals-sources-model";

const URL_KEY = "fd_";
const STORAGE_KEY = "ctem-signal-source-findings";
const PAGE_SIZE = 25;
const DEFAULT_SORT = { key: "last_seen", direction: "desc" } as const;
/** Rows one Export read asks for; Export pages until every match is read. */
const EXPORT_PAGE = 500;

/** The state of a finding at its source, as the table names it. @i18n-keys */
const FINDING_STATE_LABEL = { open: "Open (finding)", fixed: "Fixed (finding)" } as const satisfies Record<string, string>;
/** The severities a finding carries, most severe first (the filter's order). */
const SEVERITIES = ["critical", "high", "medium", "low"] as const;

export function ExposureFindingsTable({
  provider,
  integrationId,
  pathLabel,
}: {
  provider: string;
  integrationId: string;
  /** The name of a trigger path id, as the page names its paths. */
  pathLabel: (pathId: string) => string;
}) {
  const { t_i18n } = useFormatter();
  const [searchParams] = useSearchParams();
  const table = readTableState(searchParams, URL_KEY, { sort: DEFAULT_SORT, pageSize: storedPageSize(STORAGE_KEY, PAGE_SIZE) });
  const sort = table.sort ?? DEFAULT_SORT;
  const query: ExposureSourceFindingsQuery = {
    provider,
    integrationId,
    q: table.search,
    states: table.filters.state ?? [],
    kinds: table.filters.kind ?? [],
    severities: table.filters.severity ?? [],
    sort: sort.key,
    direction: sort.direction,
    offset: table.page * table.pageSize,
    limit: table.pageSize,
  };
  const { data, isLoading, isError, refetch } = useExposureSourceFindings(query);
  const rows = data?.findings ?? [];
  const unfiltered = !table.search && !Object.values(table.filters).some((v) => v.length > 0);
  // A source that produced nothing yet: one line, never an empty table (Sam's rule: no empty clutter).
  if (!isLoading && !isError && unfiltered && (data?.total ?? 0) === 0) {
    return (
      <Card data-testid="ctem-signal-source-findings-list">
        <CardHeader>
          <CardTitle>{t_i18n("Findings")}</CardTitle>
        </CardHeader>
        <CardContent>
          <p className="content-compact text-default-secondary" data-testid="ctem-signal-source-findings-none">
            {t_i18n("This source has produced no finding yet.")}
          </p>
        </CardContent>
      </Card>
    );
  }

  const exportRows = async (): Promise<ExposureFindingRow[]> => {
    const out: ExposureFindingRow[] = [];
    for (let offset = 0; ; offset += EXPORT_PAGE) {
      const page = await api.get<{ findings: ExposureFindingRow[]; total: number }>(
        exposureSourceFindingsUrl({ ...query, offset, limit: EXPORT_PAGE }),
      );
      out.push(...page.findings);
      if (page.findings.length < EXPORT_PAGE || out.length >= page.total) return out;
    }
  };

  const columns: DataTableColumn<ExposureFindingRow>[] = [
    {
      key: "finding",
      header: "Finding",
      fill: true,
      sortValue: (f) => (f.title || f.finding_key).toLowerCase(),
      csv: (f) => f.title || f.finding_key,
      cell: (f) =>
        f.source_link ? (
          <a href={f.source_link} target="_blank" rel="noreferrer" className="block min-w-[12rem] text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus">
            <TruncatedText text={f.title || f.finding_key} className="block" />
          </a>
        ) : (
          <TruncatedText text={f.title || f.finding_key} className="block min-w-[12rem]" />
        ),
      interactive: true,
    },
    {
      key: "kind",
      header: "Type",
      sortValue: (f) => f.kind,
      csv: (f) => f.kind,
      cell: (f) => <span className="whitespace-nowrap">{t_i18n(findingKindLabel(f.kind))}</span>,
      hideable: true,
    },
    {
      key: "trigger_path",
      header: "Trigger path",
      sortValue: (f) => f.trigger_path ?? "",
      csv: (f) => f.trigger_path ?? "",
      cell: (f) => (f.trigger_path ? <TruncatedText text={pathLabel(f.trigger_path)} className="block max-w-[14rem]" /> : <span className="text-default-secondary">-</span>),
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "severity",
      header: "Severity",
      sortValue: (f) => f.severity ?? "",
      csv: (f) => f.severity ?? "",
      cell: (f) => <span className="whitespace-nowrap">{f.severity ? t_i18n(severityLabelKey(f.severity)) : "-"}</span>,
      hideable: true,
    },
    {
      key: "asset",
      header: "Asset",
      sortValue: (f) => f.asset_key.toLowerCase(),
      csv: (f) => f.asset_key,
      cell: (f) => <TruncatedText text={f.asset_key} className="block max-w-[14rem]" />,
      hideable: true,
    },
    {
      key: "case",
      header: "Case",
      csv: (f) => (f.case ? `${f.case.title} (${f.case.state})` : ""),
      cell: (f) =>
        f.case ? (
          <span className="flex min-w-0 items-center gap-2">
            <Link to={caseDetailPath(f.case.id)} className="min-w-0 text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus">
              <TruncatedText text={f.case.title} className="block max-w-[14rem]" />
            </Link>
            {f.case.state in CASE_STATE_LABEL && <CaseStateChip state={f.case.state as CtemCaseState} />}
          </span>
        ) : (
          <span className="whitespace-nowrap text-default-secondary">{t_i18n("No case")}</span>
        ),
      interactive: true,
      hideable: true,
    },
    {
      key: "last_seen",
      header: "Last seen",
      firstSort: "desc",
      sortValue: (f) => f.last_seen_at ?? "",
      csv: (f) => f.last_seen_at ?? "",
      cell: (f) => <DateTimeCell value={f.last_seen_at} />,
    },
    {
      key: "finding_key",
      header: "CVE or indicator",
      csv: (f) => f.finding_key,
      cell: (f) => <TruncatedText text={f.finding_key} className="block max-w-[14rem] font-mono" />,
      hideable: true,
      defaultHidden: true,
    },
    {
      key: "state",
      header: "State",
      sortValue: (f) => f.state,
      csv: (f) => f.state,
      cell: (f) => <span className="whitespace-nowrap">{t_i18n(FINDING_STATE_LABEL[f.state as keyof typeof FINDING_STATE_LABEL] ?? f.state)}</span>,
      hideable: true,
      defaultHidden: true,
    },
    {
      key: "first_seen",
      header: "First seen",
      firstSort: "desc",
      sortValue: (f) => f.first_seen_at ?? "",
      csv: (f) => f.first_seen_at ?? "",
      cell: (f) => <DateTimeCell value={f.first_seen_at} />,
      hideable: true,
      defaultHidden: true,
    },
  ];

  return (
    <Card data-testid="ctem-signal-source-findings-list">
      <CardHeader>
        <CardTitle>{t_i18n("Findings")}</CardTitle>
      </CardHeader>
      <CardContent>
        <DataTable<ExposureFindingRow>
          rows={rows}
          columns={nonEmptyColumns(columns, rows)}
          rowKey={(f) => f.id}
          server={{ total: data?.total ?? 0 }}
          urlKey={URL_KEY}
          storageKey={STORAGE_KEY}
          defaultSort={DEFAULT_SORT}
          defaultPageSize={PAGE_SIZE}
          searchPlaceholder={t_i18n("Search findings by title, key or asset")}
          filters={[
            { key: "state", label: "State", options: Object.entries(FINDING_STATE_LABEL).map(([value, label]) => ({ value, label: t_i18n(label) })) },
            { key: "kind", label: "Type", options: Object.entries(FINDING_KIND_LABEL).map(([value, label]) => ({ value, label: t_i18n(label) })) },
            { key: "severity", label: "Severity", options: SEVERITIES.map((value) => ({ value, label: t_i18n(severityLabelKey(value)) })) },
          ]}
          exportName="ctem-signal-source-findings"
          exportRows={exportRows}
          isLoading={isLoading && !data}
          isError={isError}
          onRetry={() => void refetch()}
          emptyLabel={t_i18n("This source has produced no finding yet.")}
          noResultsLabel={t_i18n("No finding matches this search")}
          rowTestId="ctem-signal-source-finding"
        />
      </CardContent>
    </Card>
  );
}
