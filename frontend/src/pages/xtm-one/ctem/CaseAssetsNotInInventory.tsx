// SPDX-License-Identifier: Apache-2.0

/**
 * "Named in evidence, not in inventory" on a case page (#2890): the hosts a signal's
 * evidence named (an EDR alert, a scanner finding) that the organization inventory
 * does not hold. They are part of the patch scope but no inventory row stands behind
 * them, so they are listed apart from Affected assets and never counted in its total.
 * Each row counts the case's signals that named the host. Nothing renders when the
 * case has none. Past the server's caps, the total counts every host and a toolbar
 * tip says how many are not listed, as Affected assets does.
 *
 * #5614: each row names the source that named the host, and a host known only by a raw
 * device id (a GUID or a long hex machine id no asset holds) reads as a device with no
 * name, its id kept in the cell's tooltip, the search and the export, never as its label.
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { InfoTip } from "@/components/ui/info-tip";
import { SourceBadge } from "@/components/ui/source-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { signalProviderName } from "@/lib/signal-provider-name";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";

interface Row {
  name: string;
  signals: number;
  /** The providers of the signals that named the host, each once, in first-seen order (#5614). */
  sources: string[];
}

/** A case issue as this card reads it: a restricted row carries no host list. */
type NamingIssue = { assets_not_in_inventory?: string[]; source_provider?: string } | { restricted: true };

// A GUID, or a long hex machine id: an identifier, never a host name a person reads (#5614).
const RAW_ID = /^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,})$/i;

/** Is this host name a raw device id rather than a hostname, an FQDN or an IP? (#5614) */
export function isRawDeviceId(name: string): boolean {
  return RAW_ID.test(name.trim());
}

function namingProvider(issue: NamingIssue): string | undefined {
  return "source_provider" in issue ? issue.source_provider || undefined : undefined;
}

function namedHosts(issue: NamingIssue): string[] {
  return "assets_not_in_inventory" in issue ? (issue.assets_not_in_inventory ?? []) : [];
}

/**
 * One row per host, with how many of the case's signals named it and the sources of those signals
 * (folded by lower case, as the server does).
 */
export function notInInventoryRows(names: string[], issues: readonly NamingIssue[] | undefined): Row[] {
  const counts = new Map<string, number>();
  const sources = new Map<string, string[]>();
  for (const issue of issues ?? []) {
    const provider = namingProvider(issue);
    for (const key of new Set(namedHosts(issue).map((n) => n.trim().toLowerCase()))) {
      counts.set(key, (counts.get(key) ?? 0) + 1);
      const seen = sources.get(key) ?? [];
      if (provider && !seen.includes(provider)) sources.set(key, [...seen, provider]);
    }
  }
  return names.map((name) => {
    const key = name.trim().toLowerCase();
    return { name, signals: counts.get(key) ?? 0, sources: sources.get(key) ?? [] };
  });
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
  const sourceNames = (r: Row) => r.sources.map((p) => signalProviderName(p, t_i18n)).join(", ");
  const label = (r: Row) => (isRawDeviceId(r.name) ? t_i18n("Device with no name") : r.name);
  const columns: DataTableColumn<Row>[] = [
    {
      key: "name",
      header: "Asset",
      // A raw device id reads as a device with no name; the id stays in the product tooltip, on hover and focus (UX r1 B3 on #5635).
      cell: (r) =>
        isRawDeviceId(r.name) ? (
          <TruncatedText text={label(r)} tip={r.name} className="max-w-[14rem] @4xl:max-w-none text-default-secondary" />
        ) : (
          <TruncatedText text={r.name} className="max-w-[14rem] @4xl:max-w-none" />
        ),
      sortValue: (r) => label(r).toLowerCase(),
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
    },
    {
      key: "sources",
      header: "Sources",
      // Each provider by its mark and name, as the Signals page draws the same key (UX r1 B1 on #5635).
      cell: (r) => (
        <span className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
          {r.sources.map((p) => (
            <SourceBadge key={p} source={p} label={signalProviderName(p, t_i18n)} testId="ctem-case-asset-not-in-inventory-source" markUnknown />
          ))}
        </span>
      ),
      sortValue: (r) => sourceNames(r).toLowerCase(),
      csv: (r) => sourceNames(r),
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
        <p className="text-default-secondary">
          {t_i18n("A source named these hosts in its evidence, but no inventory record stands behind them: they are blind spots until an inventory source reports them.")}
        </p>
        <DataTable
          fill
          framed={false}
          rows={rows}
          columns={columns}
          noFilters="host names only, no attribute to filter on: the search is the only narrowing"
          rowKey={(r) => r.name}
          searchFields={(r) => [r.name, label(r), sourceNames(r)]}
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
