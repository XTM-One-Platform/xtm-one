// SPDX-License-Identifier: Apache-2.0

/**
 * "Findings" on a case page (#5596): the exposure findings whose signal joined this case, the same observation read
 * by its source (same provider, same source id), open first. Each row opens the finding's own page; the asset is the
 * inventory asset's name. Nothing renders when the case has no finding (a case opened from an alert, a run).
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { TruncatedText } from "@/components/ui/truncated-text";
import { type ExposureFindingRow, findingPath, useCaseFindings } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { severityLabelKey } from "./ctem-viz";
import { findingAssetName } from "./FindingFacts";
import { findingStateColumn } from "./finding-state";
import { findingValue } from "./finding-value";
import { sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";

export function CaseFindings({ caseId }: { caseId: string }) {
  const { t_i18n } = useFormatter();
  const { data } = useCaseFindings(caseId);
  const rows = data?.findings ?? [];
  if (rows.length === 0) return null;
  const columns: DataTableColumn<ExposureFindingRow>[] = [
    {
      key: "finding",
      header: "Finding",
      fill: true,
      className: "min-w-[9.5rem]",
      headerClassName: "min-w-[9.5rem]",
      sortValue: (f) => findingValue(f).toLowerCase(),
      csv: (f) => findingValue(f),
      cell: (f) => <TruncatedText text={findingValue(f)} className="block" />,
    },
    findingStateColumn<ExposureFindingRow>(t_i18n),
    {
      key: "asset",
      header: "Asset",
      sortValue: (f) => findingAssetName(f).toLowerCase(),
      csv: (f) => findingAssetName(f),
      cell: (f) => <TruncatedText text={findingAssetName(f)} className="block max-w-[12rem]" />,
      hideable: true,
    },
    {
      key: "source",
      header: "Source",
      sortValue: (f) => f.source_provider,
      csv: (f) => f.source_provider,
      cell: (f) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <SourceLogo source={f.source_provider} />
          <TruncatedText text={sourceLabel(t_i18n, f.source_provider)} className="max-w-[8rem]" />
        </span>
      ),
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
      key: "last_seen",
      header: "Last seen (column)",
      firstSort: "desc",
      sortValue: (f) => f.last_seen_at ?? "",
      csv: (f) => f.last_seen_at ?? "",
      cell: (f) => <DateTimeCell value={f.last_seen_at} />,
    },
  ];
  return (
    <Card data-testid="ctem-case-findings" className="flex flex-col">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.findings}>{t_i18n("Findings")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        <DataTable<ExposureFindingRow>
          framed={false}
          rows={rows}
          columns={columns}
          noFilters="a case holds a few findings: the search is the only narrowing"
          rowKey={(f) => f.id}
          rowHref={(f) => findingPath(f.id)}
          searchFields={(f) => [findingValue(f), findingAssetName(f), f.finding_key]}
          searchPlaceholder={t_i18n("Search findings")}
          defaultPageSize={10}
          exportName="ctem-case-findings"
          urlKey="cf_"
          totalAll={data?.total ?? rows.length}
          emptyLabel={t_i18n("No finding")}
          rowTestId="ctem-case-finding-row"
        />
      </CardContent>
    </Card>
  );
}
