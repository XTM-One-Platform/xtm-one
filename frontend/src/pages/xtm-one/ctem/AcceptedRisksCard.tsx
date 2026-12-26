// SPDX-License-Identifier: Apache-2.0

/**
 * The accepted risks in force (#6744), whether accepted on a case or entered directly, the first to end first. Read
 * from the ledger, never from the organization profile, and read only here: the row of a risk accepted on a case opens that case.
 */
import { useEffect, useRef } from "react";
import { useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";

import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { SettingsCard } from "@/components/ui/settings-form";
import { useActiveAcceptedRisks, type AcceptedRisk } from "@/hooks/api/useCtemAcceptedRisksApi";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { ACCEPTED_RISKS_CARD, PROFILE_CARD_PARAM } from "@/lib/organization-profile-tabs";

const RisksIcon = ({ className }: { className?: string }) => <Icon name="circle-check" size={16} className={className} aria-hidden />;

export function AcceptedRisksCard() {
  const { t_i18n, intl } = useFormatter();
  const { data, isLoading, isError } = useActiveAcceptedRisks();
  const [params] = useSearchParams();
  const card = useRef<HTMLDivElement>(null);
  const linked = params.get(PROFILE_CARD_PARAM) === ACCEPTED_RISKS_CARD;
  useEffect(() => {
    if (linked) card.current?.scrollIntoView?.({ block: "start" });
  }, [linked]);

  const covers = (risk: AcceptedRisk): string => {
    if (risk.covers.kind === "everywhere") return t_i18n("Everywhere");
    // The API lists the first names only: the others are counted, never left out in silence.
    if (risk.covers.kind === "place") return risk.covers.count > 1 ? `${risk.covers.names[0]} +${risk.covers.count - 1}` : (risk.covers.names[0] ?? "-");
    return risk.covers.count ? t_i18n("{count, plural, one {# device} other {# devices}}", { count: risk.covers.count }) : "-";
  };
  const endsOn = (risk: AcceptedRisk): string => (risk.expires_at ? formatEndDay(intl, risk.expires_at) : t_i18n("No end date"));

  const columns: DataTableColumn<AcceptedRisk>[] = [
    { key: "title", header: "Accepted risk", cell: (risk) => risk.title, sortValue: (risk) => risk.title.toLowerCase(), csv: (risk) => risk.title },
    { key: "covers", header: "Covers", hideable: true, cell: (risk) => <span className="whitespace-nowrap" title={risk.covers.names.join(", ") || undefined}>{covers(risk)}</span>, csv: covers },
    {
      key: "owner",
      header: "Owner",
      hideable: true,
      cell: (risk) => risk.owner?.name || "-",
      sortValue: (risk) => risk.owner?.name.toLowerCase() ?? "",
      csv: (risk) => risk.owner?.name ?? "",
    },
    {
      key: "expires_at",
      header: "Expires on",
      cell: endsOn,
      // No end date sorts after every date.
      sortValue: (risk) => risk.expires_at ?? "9999",
      firstSort: "asc",
      csv: (risk) => risk.expires_at?.slice(0, 10) ?? "",
    },
    {
      key: "case",
      header: "Case",
      hideable: true,
      cell: (risk) => risk.case?.title ?? "-",
      csv: (risk) => risk.case?.title ?? "",
    },
  ];

  return (
    <div ref={card}>
      <SettingsCard
        data-testid="ctem-accepted-risks-card"
        icon={RisksIcon}
        title={t_i18n("Accepted risks")}
        description={t_i18n("Every risk accepted on a case or directly, until its end date.")}
      >
        {isError ? (
          <p className="text-default-secondary" role="alert">{t_i18n("Failed to load this section")}</p>
        ) : (
          <DataTable
            rows={data?.items ?? []}
            columns={columns}
            isLoading={isLoading}
            rowKey={(risk) => risk.id}
            searchFields={(risk) => [risk.title, risk.reason, risk.owner?.name ?? "", risk.case?.title ?? "", ...risk.cves, ...risk.covers.names]}
            searchPlaceholder={t_i18n("Search...")}
            noFilters="the accepted risks in force, searched and sorted; the ledger page carries the filters"
            exportName="accepted-risks"
            urlKey="oar_"
            storageKey="ctem-accepted-risks-card"
            emptyLabel={t_i18n("No accepted risk")}
            rowTestId="ctem-accepted-risk-row"
            rowHref={(risk) => (risk.case ? `/ctem/cases/${risk.case.id}` : undefined)}
          />
        )}
        {data && data.hidden > 0 && (
          <p className="content-compact text-default-secondary" data-testid="ctem-accepted-risks-hidden">
            {t_i18n("{count, plural, one {# more was accepted on a case you cannot see.} other {# more were accepted on cases you cannot see.}}", { count: data.hidden })}
          </p>
        )}
      </SettingsCard>
    </div>
  );
}
