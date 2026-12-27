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
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useActiveAcceptedRisks, type AcceptedRisk } from "@/hooks/api/useCtemAcceptedRisksApi";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { exactCount, formatCount } from "@/lib/number-format";
import { ACCEPTED_RISKS_CARD, PROFILE_CARD_PARAM } from "@/lib/organization-profile-tabs";
import { cn } from "@/lib/utils";

const RisksIcon = ({ className }: { className?: string }) => <Icon name="circle-check" size={16} className={className} aria-hidden />;

type CoversOf = AcceptedRisk["covers"];

/** Where a risk applies in words, its figures written by `figure`; `rest` counts the places `name` leaves out. */
function coversText(covers: CoversOf, t_i18n: ReturnType<typeof useFormatter>["t_i18n"], figure: (count: number) => string): { name: string; rest: string } {
  if (covers.kind === "everywhere") return { name: t_i18n("Everywhere"), rest: "" };
  if (covers.kind === "place") return { name: covers.names[0] ?? "-", rest: covers.count > 1 ? `+${figure(covers.count - 1)}` : "" };
  if (!covers.count) return { name: "-", rest: "" };
  return { name: t_i18n("{count, plural, one {{shown} device} other {{shown} devices}}", { count: covers.count, shown: figure(covers.count) }), rest: "" };
}

/** Where a risk applies, on one line. Its tooltip gives the exact count, the first names (the API lists no more) and how many others. */
function Covers({ covers }: { covers: CoversOf }) {
  const { t_i18n, intl } = useFormatter();
  const { name, rest } = coversText(covers, t_i18n, (count) => formatCount(intl.locale, count));
  const listed = covers.kind === "devices" ? covers.names.length > 0 : covers.kind === "place" && covers.count > 1;
  if (!listed) return <TruncatedText text={name} />;
  const more = covers.count - covers.names.length;
  return (
    <Tip
      content={
        <span className="block break-words">
          <span className="block font-medium">
            {covers.kind === "devices"
              ? t_i18n("{count, plural, one {# device} other {# devices}}", { count: covers.count })
              : t_i18n("{count, plural, one {# group or asset} other {# groups or assets}}", { count: covers.count })}
          </span>
          {covers.names.map((each) => (
            <span key={each} className="block">{each}</span>
          ))}
          {more > 0 && <span className="block">{t_i18n("and {count, plural, one {# more} other {# more}}", { count: more })}</span>}
        </span>
      }
    >
      {/* A tab stop in a row that opens a case too: these names are written nowhere else on the card. */}
      <span tabIndex={0} className={cn("flex w-fit max-w-full items-center gap-1", TIP_WRAP_FOCUS_RING)} data-testid="ctem-accepted-risk-covers">
        <span className="min-w-0 truncate">{name}</span>
        {rest && <span className="shrink-0 text-default-secondary">{rest}</span>}
      </span>
    </Tip>
  );
}

/** The risks accepted on cases the reader cannot see, counted beside the total. */
function HiddenRisks({ count }: { count: number }) {
  const { t_i18n, intl } = useFormatter();
  return (
    <Tip content={t_i18n("{count, plural, one {# risk was accepted on a case you cannot see.} other {# risks were accepted on cases you cannot see.}}", { count })}>
      <span tabIndex={0} className={cn("whitespace-nowrap content-compact text-default-secondary", TIP_WRAP_FOCUS_RING)} data-testid="ctem-accepted-risks-hidden">
        {t_i18n("{count, plural, one {{shown} hidden risk} other {{shown} hidden risks}}", { count, shown: formatCount(intl.locale, count) })}
      </span>
    </Tip>
  );
}

export function AcceptedRisksCard() {
  const { t_i18n, intl } = useFormatter();
  const { data, isLoading, isError, refetch } = useActiveAcceptedRisks();
  const [params] = useSearchParams();
  const card = useRef<HTMLDivElement>(null);
  const linked = params.get(PROFILE_CARD_PARAM) === ACCEPTED_RISKS_CARD;
  useEffect(() => {
    if (linked) card.current?.scrollIntoView?.({ block: "start" });
  }, [linked]);

  const hidden = isError ? 0 : (data?.hidden ?? 0);
  const endsOn = (risk: AcceptedRisk): string => (risk.expires_at ? formatEndDay(intl, risk.expires_at) : t_i18n("No end date"));

  const columns: DataTableColumn<AcceptedRisk>[] = [
    { key: "title", header: "Accepted risk", cell: (risk) => risk.title, sortValue: (risk) => risk.title.toLowerCase(), csv: (risk) => risk.title },
    {
      key: "covers",
      header: "Covers",
      hideable: true,
      width: 168,
      cell: (risk) => <Covers covers={risk.covers} />,
      csv: (risk) => {
        const { name, rest } = coversText(risk.covers, t_i18n, (count) => exactCount(intl.locale, count));
        return rest ? `${name} ${rest}` : name;
      },
    },
    {
      key: "owner",
      header: "Owner",
      hideable: true,
      width: 128,
      cell: (risk) => risk.owner?.name || "-",
      sortValue: (risk) => risk.owner?.name.toLowerCase() ?? "",
      csv: (risk) => risk.owner?.name ?? "",
    },
    {
      key: "expires_at",
      header: "Expires on",
      width: 136,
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
        <DataTable
          rows={data?.items ?? []}
          columns={columns}
          // Long device names and case titles are cut on one line: the five columns fit at 1080, every row the same height.
          layout="fixed"
          isLoading={isLoading}
          isError={isError}
          errorLabel={t_i18n("Failed to load this section")}
          onRetry={() => void refetch()}
          rowKey={(risk) => risk.id}
          searchFields={(risk) => [risk.title, risk.reason, risk.owner?.name ?? "", risk.case?.title ?? "", ...risk.cves, ...risk.covers.names]}
          searchPlaceholder={t_i18n("Search...")}
          noFilters="the accepted risks in force, searched and sorted; the ledger page carries the filters"
          toolbar={hidden > 0 ? <HiddenRisks count={hidden} /> : undefined}
          exportName="accepted-risks"
          urlKey="oar_"
          storageKey="ctem-accepted-risks-card"
          emptyLabel={hidden > 0 ? t_i18n("No accepted risk you can see") : t_i18n("No accepted risk")}
          rowTestId="ctem-accepted-risk-row"
          rowHref={(risk) => (risk.case ? `/ctem/cases/${risk.case.id}` : undefined)}
        />
      </SettingsCard>
    </div>
  );
}
