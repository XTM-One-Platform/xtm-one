// SPDX-License-Identifier: Apache-2.0

/**
 * The findings one signal source produced (#5213), the last section of its page: what the source actually read,
 * one row per finding, paged, sorted and filtered on the server (`GET /exposure-findings/by-source`), so a source of
 * thousands of findings stays one bounded read. Export reads every match, never the page alone.
 *
 * Shown by default: the finding, its state at the source (#5287, the shared Finding state column), its type, its
 * trigger path, its severity, its asset, the case it joined (with the case state, headed "Case (state)") and its last
 * sighting, newest first. Behind Columns: the CVE or indicator key and its first sighting. A column empty on every
 * row of the page is left out (no empty column on screen). A click on the whole row opens the finding in its detail
 * dialog (#5293), the case it joined one link away inside, never a link in a cell (#12070).
 */
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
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
import { FindingDetailDialog } from "../FindingDetailDialog";
import { findingSoftwareColumn } from "../finding-software";
import { CASE_STATE_LABEL, CaseStateChip } from "../cases-shared";
import { severityLabelKey } from "../ctem-viz";
import { findingStateColumn, findingStateFilter } from "../finding-state";
import { findingValue } from "../finding-value";
import { nonEmptyColumns } from "./source-findings";
import { FINDING_KIND_ONE_LABEL, findingKindOneLabel } from "./signals-sources-model";

const URL_KEY = "fd_";
const STORAGE_KEY = "ctem-signal-source-findings";
const PAGE_SIZE = 25;
const DEFAULT_SORT = { key: "last_seen", direction: "desc" } as const;
/** Rows one Export read asks for; Export pages until every match is read. */
const EXPORT_PAGE = 500;

/** The severities a finding carries, most severe first (the filter's order). */
const SEVERITIES = ["critical", "high", "medium", "low"] as const;

export function SourceFindingsSection({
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
  // #5293: a click on the whole row opens the finding with every field it carries, its case one link away inside.
  const [opened, setOpened] = useState<ExposureFindingRow | null>(null);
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
      // The fill column keeps a real floor in the table layout (the cell's own min width, never one on the text inside
      // it, which painted the title under the next cells at 1080: UX r1 B1 on #5218). The floor holds a whole CVE (the
      // version lives in Software), so a long software name shrinks the Software column first (UX r1 B1 on #5299).
      className: "min-w-[9.5rem]",
      headerClassName: "min-w-[9.5rem]",
      // #5242: what the finding is (its port, CVE, check), never the asset its title ends on.
      sortValue: (f) => findingValue(f).toLowerCase(),
      csv: (f) => findingValue(f),
      cell: (f) => <TruncatedText text={findingValue(f)} className="block" />,
    },
    findingSoftwareColumn<ExposureFindingRow>(),
    findingStateColumn<ExposureFindingRow>(t_i18n),
    {
      key: "kind",
      header: "Type",
      sortValue: (f) => f.kind,
      csv: (f) => f.kind,
      // Capped so a long kind (fr "Erreur de configuration") is cut, never widens the table past its card at 1080
      // (UX r2 B1 on #5218).
      cell: (f) => <TruncatedText text={t_i18n(findingKindOneLabel(f.kind))} className="block max-w-[8rem]" />,
      hideable: true,
      // Steps aside in the 794 px card at 1080 once Software joined the table (es 805/794 measured on #5299), one click
      // away in Columns.
      hideBelow: "6xl",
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
      cell: (f) => <TruncatedText text={f.asset_key} className="block max-w-[12rem]" />,
      hideable: true,
      // Steps aside in a card narrower than 72rem (1080 screens), one click away in Columns, so the finding keeps its
      // width beside the case (UX r1 B1 on #5218).
      hideBelow: "6xl",
    },
    {
      key: "case",
      // The case this finding joined, with the case's own state: never the finding's (#5287).
      header: "Case (state)",
      csv: (f) => (f.case ? `${f.case.title} (${f.case.state})` : ""),
      cell: (f) =>
        f.case ? (
          <span className="flex min-w-0 items-center gap-2">
            <TruncatedText text={f.case.title} className="block max-w-[8rem]" />
            {f.case.state in CASE_STATE_LABEL && <CaseStateChip state={f.case.state as CtemCaseState} />}
          </span>
        ) : (
          <span className="whitespace-nowrap text-default-secondary">{t_i18n("No case")}</span>
        ),
      hideable: true,
    },
    {
      key: "last_seen",
      // A column header of its own (fr "Dernière vue", es "Última vez"): the long sentence of "Last seen" pushed the
      // table past its card at 1080 (UX r2 B1 on #5218).
      header: "Last seen (column)",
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
          onRowClick={setOpened}
          server={{ total: data?.total ?? 0 }}
          urlKey={URL_KEY}
          storageKey={STORAGE_KEY}
          defaultSort={DEFAULT_SORT}
          defaultPageSize={PAGE_SIZE}
          searchPlaceholder={t_i18n("Search findings by title, key or asset")}
          filters={[
            findingStateFilter<ExposureFindingRow>(t_i18n),
            { key: "kind", label: "Type", options: Object.entries(FINDING_KIND_ONE_LABEL).map(([value, label]) => ({ value, label: t_i18n(label) })) },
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
        <FindingDetailDialog finding={opened} onClose={() => setOpened(null)} pathLabel={pathLabel} />
      </CardContent>
    </Card>
  );
}
