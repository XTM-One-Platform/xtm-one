// SPDX-License-Identifier: Apache-2.0

/**
 * "Named in evidence, not in inventory" on a case page (#2890): the hosts a signal's
 * evidence named (an EDR alert, a scanner finding) that the organization inventory
 * does not hold. They are part of the patch scope but no inventory row stands behind
 * them, so they are listed apart from Affected assets and never counted in its total.
 * Each row counts the case's signals that named the host. Nothing renders when the
 * case has none. Past the server's caps, the total counts every host and a toolbar
 * tip says how many are not listed, as Affected assets does.
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { InfoTip } from "@/components/ui/info-tip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";

interface Row {
  name: string;
  signals: number;
}

/** A case issue as this card reads it: a restricted row carries no host list. */
type NamingIssue = { assets_not_in_inventory?: string[] } | { restricted: true };

function namedHosts(issue: NamingIssue): string[] {
  return "assets_not_in_inventory" in issue ? (issue.assets_not_in_inventory ?? []) : [];
}

/** One row per host, with how many of the case's signals named it (folded by lower case, as the server does). */
export function notInInventoryRows(names: string[], issues: readonly NamingIssue[] | undefined): Row[] {
  const counts = new Map<string, number>();
  for (const issue of issues ?? []) {
    for (const key of new Set(namedHosts(issue).map((n) => n.trim().toLowerCase()))) {
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
  }
  return names.map((name) => ({ name, signals: counts.get(name.trim().toLowerCase()) ?? 0 }));
}

export function CaseAssetsNotInInventory({
  names,
  issues,
  more = 0,
}: {
  names: string[] | undefined;
  issues?: readonly NamingIssue[];
  /** How many more hosts the server counted past its caps, never named (#2890). */
  more?: number;
}) {
  const { t_i18n, intl } = useFormatter();
  if (!names || names.length === 0) return null;
  const rows = notInInventoryRows(names, issues);
  const columns: DataTableColumn<Row>[] = [
    {
      key: "name",
      header: "Asset",
      cell: (r) => <TruncatedText text={r.name} className="max-w-[14rem] @4xl:max-w-none" />,
      sortValue: (r) => r.name.toLowerCase(),
      csv: (r) => r.name,
    },
    {
      key: "signals",
      header: "Signals",
      align: "right",
      cell: (r) => formatCount(intl.locale, r.signals),
      sortValue: (r) => r.signals,
      csv: (r) => r.signals,
      firstSort: "desc",
      hideable: true,
      // The last column takes the free width; the others stay on one line beside it (#2750, #4188).
      fill: true,
    },
  ];
  return (
    <Card data-testid="ctem-case-assets-not-in-inventory" className="flex flex-col">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.affected_assets}>{t_i18n("Named in evidence, not in inventory")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        <p className="text-default-secondary">{t_i18n("Hosts a source named in its evidence that the asset inventory does not hold.")}</p>
        <DataTable
          fill
          framed={false}
          rows={rows}
          columns={columns}
          noFilters="host names only, no attribute to filter on: the search is the only narrowing"
          rowKey={(r) => r.name}
          searchFields={(r) => [r.name]}
          searchPlaceholder={t_i18n("Search asset")}
          defaultSort={{ key: "signals", direction: "desc" }}
          defaultPageSize={10}
          exportName="ctem-case-assets-not-in-inventory"
          urlKey="ni_"
          totalAll={rows.length + more}
          toolbar={
            more > 0 ? (
              <InfoTip
                label={t_i18n("Assets not listed")}
                content={t_i18n("{count, plural, one {# more asset not listed} other {# more assets not listed}}", { count: more })}
              />
            ) : undefined
          }
          emptyLabel={t_i18n("No asset")}
          rowTestId="ctem-case-asset-not-in-inventory-row"
        />
      </CardContent>
    </Card>
  );
}
