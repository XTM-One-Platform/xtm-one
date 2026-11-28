// SPDX-License-Identifier: Apache-2.0

/**
 * "Named in evidence, not in inventory" on a case page (#2890): the hosts a signal's
 * evidence named (an EDR alert, a scanner finding) that the organization inventory
 * does not hold. They are part of the patch scope but no inventory row stands behind
 * them, so they are listed apart from Affected assets and never counted in its total.
 * Nothing renders when the case has none.
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";

interface Row {
  name: string;
}

export function CaseAssetsNotInInventory({ names }: { names: string[] | undefined }) {
  const { t_i18n } = useFormatter();
  if (!names || names.length === 0) return null;
  const rows: Row[] = names.map((name) => ({ name }));
  const columns: DataTableColumn<Row>[] = [
    {
      key: "name",
      header: "Asset",
      cell: (r) => <TruncatedText text={r.name} className="max-w-[14rem] @4xl:max-w-none" />,
      sortValue: (r) => r.name.toLowerCase(),
      csv: (r) => r.name,
      headerClassName: "w-full",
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
          rowKey={(r) => r.name}
          searchFields={(r) => [r.name]}
          searchPlaceholder={t_i18n("Search asset")}
          defaultSort={{ key: "name", direction: "asc" }}
          defaultPageSize={10}
          exportName="ctem-case-assets-not-in-inventory"
          urlKey="ni_"
          emptyLabel={t_i18n("No asset")}
          rowTestId="ctem-case-asset-not-in-inventory-row"
        />
      </CardContent>
    </Card>
  );
}
