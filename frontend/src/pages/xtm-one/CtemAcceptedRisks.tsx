// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Cases > Accepted risks `/ctem/cases/accepted-risks` (#6744, dev-docs/ctem-accepted-risks.md): every risk
 * accepted on a case or directly, whether it is still a problem, and when it ends. A sub page of Cases, opened from its
 * header. The server filters, sorts, groups, counts and pages; the whole state is in the URL (`ar_`), so a saved view,
 * a link and the notice sent before the end open the same list. The toggles are column filters set in one press.
 */
import { useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { BackButton } from "@/components/ui/back-button";
import { CompactFigure } from "@/components/ui/compact-figure";
import { DataTable, type DataTableColumn, type DataTableFilter, type DataTableGroupBy } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { QuickFilterChips } from "@/components/ui/quick-filter-chips";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useMe } from "@/hooks/api/useAuthApi";
import {
  readEveryAcceptedRisk,
  useAcceptedRisks,
  type AcceptedRisk,
  type AcceptedRiskScope,
  type AcceptedRisksQuery,
} from "@/hooks/api/useCtemAcceptedRisksApi";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { clearFilterParams, readTableState, storedPageSize, writeTableState, type DataTableDefaults } from "@/lib/data-table-state";
import { exactCount, formatCount } from "@/lib/number-format";
import { acceptedRiskPath } from "@/lib/organization-profile-tabs";
import { AcceptedRisksBulkActions, AddAcceptedRisk } from "./ctem/AcceptedRiskActions";
import {
  HiddenRisks,
  KnownExploitedMark,
  RiskCovers,
  RiskEnds,
  RiskStatusChip,
  coversLine,
  reportedText,
} from "./ctem/accepted-risk-text";
import {
  RISKS_GROUP_PARAM,
  RISKS_SCOPE_PARAM,
  RISKS_URL_KEY,
  RISKS_VIEWS_STORAGE_KEY,
  RISK_GROUPS,
  RISK_GROUP_LABEL,
  RISK_SCOPES,
  RISK_SCOPE_LABEL,
  RISK_TOGGLES,
  RISK_TOGGLE_LABEL,
  RISK_VALUE_LABEL,
  readRiskGroup,
  readRiskScope,
  riskToggleFilter,
  flagValue,
  riskValueLabel,
  riskViewParam,
  type RiskToggle,
} from "./ctem/accepted-risks-model";
import { CaseSeverityChip } from "./ctem/case-loop";
import { GroupByPill } from "./ctem/CasesGroupByPill";
import { ListViewsPill } from "./ctem/CasesViewsPill";

const STORAGE_KEY = "ctem-accepted-risks";
const PAGE_SIZE = 25;
const DEFAULT_SORT = { key: "expires_at", direction: "asc" } as const;

/** The filters in the order the panel lists them. English, translated by the table. */
const FILTERS: readonly { key: string; label: string; ordered?: boolean }[] = [
  { key: "status", label: "Status" },
  { key: "accepted_by", label: "Accepted by" },
  { key: "owner", label: "Owner" },
  { key: "origin", label: "Comes from" },
  { key: "via", label: "How it was accepted" },
  { key: "reason_source", label: "Whose words the reason is" },
  { key: "subject", label: "Type of subject" },
  { key: "covers", label: "Covers" },
  { key: "product", label: "Product" },
  // Ordinal scales: the most urgent first, then the nearest date first.
  { key: "priority", label: "Priority", ordered: true },
  { key: "known_exploited", label: "Known exploited", ordered: true },
  { key: "ends", label: "End date", ordered: true },
  { key: "accepted", label: "Accepted on", ordered: true },
  { key: "reported", label: "Still reported", ordered: true },
  { key: "held", label: "Signals held", ordered: true },
  { key: "primary_asset", label: "Primary asset", ordered: true },
  { key: "changed_by", label: "Last changed by" },
];

export default function CtemAcceptedRisks() {
  const formatter = useFormatter();
  const { t_i18n, intl } = formatter;
  const now = useNow();
  const { data: me } = useMe();
  const [searchParams, setSearchParams] = useSearchParams();
  const [selected, setSelected] = useState<string[]>([]);
  const scope = readRiskScope(searchParams.get(RISKS_SCOPE_PARAM));
  const groupKey = readRiskGroup(searchParams.get(RISKS_GROUP_PARAM));
  const defaults: DataTableDefaults = { sort: DEFAULT_SORT, pageSize: storedPageSize(STORAGE_KEY, PAGE_SIZE) };
  const table = readTableState(searchParams, RISKS_URL_KEY, defaults);
  const query: AcceptedRisksQuery = { scope, group: groupKey === "none" ? null : groupKey, table };
  const { data, isLoading, isError, refetch } = useAcceptedRisks(query, { offset: table.page * table.pageSize, limit: table.pageSize });
  const risks = useMemo(() => data?.items ?? [], [data]);

  // Every choice made here goes back to the first page: the rows it kept are not the same.
  const write = (change: (params: URLSearchParams) => URLSearchParams) => {
    setSearchParams(
      (prev) => {
        const next = change(new URLSearchParams(prev));
        next.delete(`${RISKS_URL_KEY}page`);
        return next;
      },
      { replace: true },
    );
    setSelected([]);
  };
  const setParam = (key: string, value: string | null) =>
    write((params) => {
      if (value) params.set(key, value);
      else params.delete(key);
      return params;
    });

  const toggleOn = (toggle: RiskToggle) => {
    const filter = riskToggleFilter(toggle, me?.id ?? null);
    return filter !== null && Boolean(table.filters[filter[0]]?.includes(filter[1]));
  };
  const flip = (toggle: RiskToggle) => {
    const filter = riskToggleFilter(toggle, me?.id ?? null);
    if (!filter) return;
    const [key, value] = filter;
    write((params) => {
      const state = readTableState(params, RISKS_URL_KEY, defaults);
      const filters = { ...state.filters, [key]: toggleOn(toggle) ? state.filters[key].filter((v) => v !== value) : [value] };
      return writeTableState(params, RISKS_URL_KEY, { ...state, filters }, defaults);
    });
  };
  const facetCount = ([key, value]: [string, string]) => data?.facets[key]?.find((choice) => choice.value === value)?.count ?? (data ? 0 : undefined);

  const words = (filter: string, value: string, name: string) => {
    const label = riskValueLabel(filter, value);
    return label ? t_i18n(label) : value === "unknown" ? t_i18n("Not known") : name;
  };
  const filters: DataTableFilter<AcceptedRisk>[] = FILTERS.map(({ key, label, ordered }) => {
    // The fixed choices in their own order, then the names the ledger holds; a choice of the URL stays listed at 0.
    const fixed = key in RISK_VALUE_LABEL ? Object.keys(RISK_VALUE_LABEL[key as keyof typeof RISK_VALUE_LABEL]) : [];
    const served = data?.facets[key] ?? [];
    const names = new Map(served.map((choice) => [choice.value, choice.label]));
    const values = [...new Set([...fixed, ...names.keys(), ...(table.filters[key] ?? [])])];
    return { key, label, ordered, options: values.map((value) => ({ value, label: words(key, value, names.get(value) || t_i18n("Not known")) })) };
  });
  const facetCounts = data && Object.fromEntries(FILTERS.map(({ key }) => [key, Object.fromEntries((data.facets[key] ?? []).map((c) => [c.value, c.count]))]));

  const monthLabel = (month: string) => intl.formatDate(`${month}-01T00:00:00Z`, { month: "long", year: "numeric", timeZone: "UTC" });
  const groupBy: DataTableGroupBy<AcceptedRisk> | undefined =
    groupKey === "none"
      ? undefined
      : {
          value: (risk) =>
            groupKey === "month"
              ? (risk.expires_at ?? "").slice(0, 7)
              : groupKey === "origin"
                ? risk.origin
                : groupKey === "product"
                  ? (risk.products[0] ?? "")
                  : (risk.accepted_by?.id ?? ""),
          label: (value) => {
            if (!value) return groupKey === "month" ? t_i18n("No end date") : t_i18n("Not known");
            if (groupKey === "month") return monthLabel(value);
            if (groupKey === "accepted_by") return risks.find((risk) => risk.accepted_by?.id === value)?.accepted_by?.name || t_i18n("Unknown user");
            return words(groupKey, value, value);
          },
        };

  const day = (iso: string | null) => iso?.slice(0, 10) ?? "";
  const originText = (risk: AcceptedRisk) => risk.case?.title ?? (risk.origin === "case" ? t_i18n("A case merged or deleted since") : t_i18n("Added directly"));
  // Fixed widths: at each `hideBelow` step the columns drawn leave the title the rest, about 200 px at the least.
  const columns: DataTableColumn<AcceptedRisk>[] = [
    { key: "title", header: "Accepted risk", cell: (r) => <TruncatedText text={r.title} className="font-medium" />, sortValue: (r) => r.title, csv: (r) => r.title },
    { key: "covers", header: "Covers", hideable: true, width: 120, cell: (r) => <RiskCovers covers={r.covers} />, csv: (r) => coversLine(r.covers, formatter) },
    {
      key: "priority",
      header: "Priority",
      hideable: true,
      hideBelow: "3xl",
      width: 104,
      cell: (r) =>
        r.priority || r.known_exploited ? (
          <span className="flex items-center gap-1">
            {r.priority && <CaseSeverityChip severity={r.priority} />}
            {r.known_exploited && <KnownExploitedMark />}
          </span>
        ) : (
          "-"
        ),
      sortValue: (r) => r.priority,
      firstSort: "asc",
      csv: (r) => r.priority ?? "",
    },
    { key: "accepted_by", header: "Accepted by", hideable: true, hideBelow: "6xl", width: 120, cell: (r) => r.accepted_by?.name || t_i18n("Not known"), csv: (r) => r.accepted_by?.name ?? "" },
    { key: "accepted_at", header: "Accepted on", hideable: true, hideBelow: "9xl", width: 144, cell: (r) => <DateTimeCell value={r.accepted_at} />, sortValue: (r) => r.accepted_at, firstSort: "desc", csv: (r) => day(r.accepted_at) },
    { key: "expires_at", header: "End date", width: 212, cell: (r) => <RiskEnds risk={r} now={now} />, sortValue: (r) => r.expires_at, firstSort: "asc", csv: (r) => day(r.expires_at) },
    {
      key: "why",
      header: "Why",
      hideable: true,
      hideBelow: "7xl",
      width: 176,
      cell: (r) => <TruncatedText text={r.reason || t_i18n("No reason was given")} tip={r.reason_source ? `${r.reason}\n${words("reason_source", r.reason_source, "")}` : undefined} />,
      csv: (r) => r.reason,
    },
    {
      key: "origin",
      header: "Comes from",
      hideable: true,
      hideBelow: "8xl",
      width: 160,
      cell: (r) => <TruncatedText text={originText(r)} />,
      csv: originText,
    },
    {
      key: "reported",
      header: "Still reported",
      hint: t_i18n("How many of the issues it covers your sources still list open."),
      hideable: true,
      hideBelow: "3xl",
      width: 136,
      cell: (r) => reportedText(r, formatter),
      csv: (r) => reportedText(r, formatter),
    },
    { key: "signals_held", header: "Signals held", hint: t_i18n("Signals that open no case because this risk is accepted."), hideable: true, hideBelow: "9xl", width: 160, align: "right", cell: (r) => <CompactFigure exact={exactCount(intl.locale, r.signals_held)}>{formatCount(intl.locale, r.signals_held)}</CompactFigure>, sortValue: (r) => r.signals_held, csv: (r) => r.signals_held },
    { key: "status", header: "Status", hideable: true, hideBelow: "6xl", width: 120, cell: (r) => <RiskStatusChip risk={r} />, sortValue: (r) => r.status, csv: (r) => t_i18n(RISK_VALUE_LABEL.status[r.status]) },
    { key: "flaws", header: "Flaws", hideable: true, defaultHidden: true, width: 176, cell: (r) => <TruncatedText text={[...r.cves, ...r.subjects].join(", ") || "-"} />, csv: (r) => [...r.cves, ...r.subjects].join(", ") },
    { key: "known_exploited", header: "Known exploited", hideable: true, defaultHidden: true, width: 136, cell: (r) => words("known_exploited", flagValue(r.known_exploited), ""), csv: (r) => words("known_exploited", flagValue(r.known_exploited), "") },
    { key: "owner", header: "Owner", hideable: true, defaultHidden: true, width: 136, cell: (r) => r.owner?.name || t_i18n("Unassigned"), csv: (r) => r.owner?.name ?? "" },
    { key: "cvss", header: "CVSS", hideable: true, defaultHidden: true, width: 88, align: "right", cell: (r) => (r.cvss === null ? "-" : formatCount(intl.locale, r.cvss)), sortValue: (r) => r.cvss, csv: (r) => r.cvss ?? "" },
    { key: "epss", header: "EPSS", hideable: true, defaultHidden: true, width: 88, align: "right", cell: (r) => (r.epss === null ? "-" : `${formatCount(intl.locale, r.epss * 100)}%`), sortValue: (r) => r.epss, csv: (r) => r.epss ?? "" },
    { key: "updated_at", header: "Last change", hideable: true, defaultHidden: true, width: 144, cell: (r) => <DateTimeCell value={r.updated_at} />, sortValue: (r) => r.updated_at, firstSort: "desc", csv: (r) => day(r.updated_at) },
    { key: "changed_by", header: "Last changed by", hideable: true, defaultHidden: true, width: 136, cell: (r) => words("changed_by", r.changed_by, ""), csv: (r) => words("changed_by", r.changed_by, "") },
    { key: "ended_at", header: "Ended on", hideable: true, defaultHidden: true, width: 144, cell: (r) => <DateTimeCell value={r.ended_at} />, csv: (r) => day(r.ended_at) },
    { key: "end_reason", header: "Why it ended", hideable: true, defaultHidden: true, width: 176, cell: (r) => <TruncatedText text={r.end_reason || "-"} />, csv: (r) => r.end_reason ?? "" },
  ];

  const hidden = isError ? 0 : (data?.hidden ?? 0);
  // Drawn for whoever may change a row of the page; a row they may not change says so on its box.
  const selectable = risks.some((risk) => risk.can_change && risk.status === "active");
  const lockedBy = (id: string) => {
    const risk = risks.find((each) => each.id === id);
    if (!risk || (risk.can_change && risk.status === "active")) return undefined;
    return risk.status === "active" ? t_i18n("Only an administrator can change it") : t_i18n("It has ended: it can be read, not changed");
  };

  return (
    <div className="space-y-4">
      <BackButton to="/ctem/cases" label="Back to Cases" />
      <ListPageHeader
        title={t_i18n("Accepted risks")}
        info={t_i18n("Risks a person decided to accept, on a case or directly. Until its end date, a risk holds back the signals it covers: they open no case. On that day its case reopens and they are judged again.")}
        infoLabel={t_i18n("About accepted risks")}
        actions={data?.can_add ? <AddAcceptedRisk /> : undefined}
      />
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedFilter<AcceptedRiskScope>
          selection="radio"
          overflow="menu"
          ariaLabel={t_i18n("Accepted risks shown")}
          testId="ctem-accepted-risks-scope"
          value={scope}
          onChange={(next) => setParam(RISKS_SCOPE_PARAM, next === "active" ? null : next)}
          options={RISK_SCOPES.map((key) => ({ key, label: RISK_SCOPE_LABEL[key], count: data?.counts[key], countPending: !data }))}
        />
        <QuickFilterChips<RiskToggle>
          testId="ctem-accepted-risks-toggles"
          label={t_i18n("Narrow the accepted risks")}
          toggles={RISK_TOGGLES.map((key) => {
            const filter = riskToggleFilter(key, me?.id ?? null);
            return { key, label: t_i18n(RISK_TOGGLE_LABEL[key]), count: filter ? facetCount(filter) : undefined };
          })}
          active={RISK_TOGGLES.filter(toggleOn)}
          onToggle={flip}
        />
      </div>
      <DataTable
        rows={risks}
        columns={columns}
        layout="fixed"
        server={{ total: data?.total ?? risks.length, groupCounts: data?.group_counts }}
        facetCounts={facetCounts}
        exportRows={() => readEveryAcceptedRisk(query)}
        rowKey={(risk) => risk.id}
        rowHref={(risk) => acceptedRiskPath(risk.id)}
        selection={
          selectable
            ? { selected, onChange: setSelected, disabledReason: lockedBy, actions: <AcceptedRisksBulkActions ids={selected} onDone={() => setSelected([])} /> }
            : undefined
        }
        groupBy={groupBy}
        toolbar={
          <>
            {hidden > 0 && <HiddenRisks count={hidden} />}
            {data?.sources_read_at && (
              <Tip content={t_i18n("When your sources were read, for Still reported")}>
                <span className="hidden whitespace-nowrap content-compact text-default-secondary min-[1728px]:inline" data-testid="ctem-accepted-risks-read-at">
                  {t_i18n("Sources read at {time}", { time: intl.formatTime(data.sources_read_at, { timeStyle: "short" }) })}
                </span>
              </Tip>
            )}
            <GroupByPill keys={RISK_GROUPS} labels={RISK_GROUP_LABEL} value={groupKey} onChange={(next) => setParam(RISKS_GROUP_PARAM, next === "none" ? null : next)} testId="ctem-accepted-risks-group-by" />
            <ListViewsPill storageKey={RISKS_VIEWS_STORAGE_KEY} keeps={riskViewParam} pageParam={`${RISKS_URL_KEY}page`} testId="ctem-accepted-risks-view" />
          </>
        }
        defaultSort={DEFAULT_SORT}
        defaultPageSize={PAGE_SIZE}
        searchPlaceholder={t_i18n("Search a flaw, a product, a device, a reason or a case")}
        filtersInPill
        facetGrid
        filters={filters}
        exportName="accepted-risks"
        urlKey={RISKS_URL_KEY}
        storageKey={STORAGE_KEY}
        onClearAll={() => write((params) => clearFilterParams(params, [], RISKS_URL_KEY))}
        isLoading={isLoading && !data}
        isError={isError && !data}
        errorLabel={t_i18n("Failed to load this section")}
        onRetry={() => void refetch()}
        emptyLabel={hidden > 0 ? t_i18n("No accepted risk you can see") : t_i18n("No accepted risk")}
        noResultsLabel={t_i18n("No accepted risk matches these filters")}
        rowTestId="ctem-accepted-risk-row"
      />
    </div>
  );
}
