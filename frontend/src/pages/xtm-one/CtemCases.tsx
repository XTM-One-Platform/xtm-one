// SPDX-License-Identifier: Apache-2.0

/**
 * The CTEM Cases list `/ctem/cases` (dev-docs/ctem-cases.md section 7.2): the
 * exposures grouped by the fix they share, as the caller sees them. The API
 * returns only the cases the caller sees at least one issue of, with counts
 * computed on those (#11613), so the chips never count a case the caller
 * cannot open. One full list (#1503): no state tabs and no "Act on this first"
 * band; quick filter chips above the table (`?state=` scope, `?c_quick=` toggles),
 * open cases by default, so a case paused on a person shows on landing.
 * A List / Kanban switch (`/ctem/cases/kanban`) draws the same rows as status
 * columns, or CTEM phase columns when grouped by phase (CasesKanban).
 */
import { useMemo, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useNow } from "@/hooks/useTick";
import { caseDueFlags } from "./ctem/cases-due";
import { CASE_CREATED_RANGES, CASE_CREATED_RANGE_LABEL, caseCreatedRanges } from "./ctem/cases-created-range";
import { caseOpenedAt } from "./ctem/case-attention";
import { caseSignalTypeOptions, caseSignalTypes } from "./ctem/cases-signal-type";
import {
  CASE_QUICK_FILTER_LABEL,
  CASE_SCOPES,
  CASE_TOGGLES,
  CASE_TOGGLES_PARAM,
  CASES_DEFAULT_SORT,
  CASES_TABLE_URL_KEY,
  caseWaitFacet,
  isStalledCase,
  readCaseScope,
  readCaseToggles,
  writeCaseToggles,
  type CaseScope,
  type CaseScopeChip,
  type CaseToggle,
} from "./ctem/cases-quick-filters";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { DataTable, type DataTableColumn, type DataTableGroupBy } from "@/components/ui/data-table";
import { clearFilterParams, readTableState, storedPageSize } from "@/lib/data-table-state";
import { caseGroupLabel, caseGroupValue, readCaseGroupBy, type CaseGroupBy } from "./ctem/cases-grouping";
import { CasesGroupByPill } from "./ctem/CasesGroupByPill";
import { CasesKanban } from "./ctem/CasesKanban";
import { caseViewPath, readCaseView, type CaseView } from "./ctem/cases-kanban";
import { CasesViewsPill } from "./ctem/CasesViewsPill";
import { QuickFilterChips } from "@/components/ui/quick-filter-chips";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { caseWaitWho, caseWaitWhoLabel } from "./ctem/case-wait";
import { caseCatchUp, caseCatchUpCsv, caseCatchUpHint, caseCatchUpLabel, caseCatchUpSort } from "./ctem/case-catch-up";
import { CatchUpCell } from "./ctem/CatchUpCell";
import { CaseNextCheckCell, caseNextCheck } from "./ctem/case-next-check";
import { CaseEvidenceReadCell, caseEvidenceRead } from "./ctem/case-evidence-read";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useMe, useUserDirectoryByIds } from "@/hooks/api/useAuthApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useAuth } from "@/hooks/useAuth";
import { useCtemRights } from "@/hooks/useCtemRights";
import {
  CTEM_CASES_PAGE,
  CTEM_CASE_STATES,
  readEveryListCase,
  useCtemCaseOpening,
  useCtemCasesListPage,
  type CtemCaseOpenedBy,
  type CtemCaseSummary,
  type CtemCasesListQuery,
} from "@/hooks/api/useCtemCasesApi";
import { CasesBulkActions } from "./ctem/CasesBulkActions";
import { CasesDeleteAction } from "./ctem/CasesDeleteAction";
import { CasesFreshness } from "./ctem/CasesFreshness";
import { ACCEPTED_RISKS_PATH, CASES_CONFIGURATION_PATH } from "@/lib/organization-profile-tabs";
import { PageConfigurationButton, PageHeaderLinkButton } from "@/components/ui/page-configuration-button";
import { CaseOpeningOffEmptyState, CaseOpeningSwitch } from "./ctem/CaseOpeningSwitch";
import { CASES_DEMO_PARAM, readShowDemo } from "./ctem/cases-demo-param";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { primaryAssetsCell } from "./ctem/case-primary-assets";
import { CaseAssetsCell } from "./ctem/CaseAssetsCell";
import { caseAssetsSort, openCaseAssets } from "./ctem/case-open-assets";
import {
  CASE_PRIORITY_LABEL,
  CASE_PRIORITY_RANK,
  CASE_STATE_LABEL,
  CasePriorityChip,
  CaseOwner,
  CaseStateChip,
  CaseVersionChip,
  hasCaseVersionChip,
  useCasesEmptyLabel,
} from "./ctem/cases-shared";
import { CTEM_STAGE_CONFIG, CTEM_STAGE_KEYS } from "@/lib/constants";

/** The "Opened by" filter values (#1723), as `ctem_case_delete.origin` answers them. */
const CASE_OPENED_BY = ["signal", "split", "legacy"] as const satisfies readonly CtemCaseOpenedBy[];
/** Filter option labels. @i18n-keys */
const CASE_OPENED_BY_LABEL = {
  signal: "A signal",
  split: "A split",
  legacy: "Legacy",
} as const satisfies Record<CtemCaseOpenedBy, string>;

/** The list's page size and its per-user storage key: the request asks the size the table shows (#6141). */
const CASES_PAGE_SIZE = 25;
const CASES_STORAGE_KEY = "ctem-cases";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export default function CtemCases() {
  const { t_i18n, intl } = useFormatter();
  const { data: me } = useMe();
  const { isAdmin } = useAuth();
  const ctemRights = useCtemRights();
  const [searchParams, setSearchParams] = useSearchParams();
  // The demo copies (#3475) by the hidden route alone (#3549): `?c_demo=1`, administrators only,
  // no control on screen says they exist.
  const showDemo = isAdmin && readShowDemo(searchParams.get(CASES_DEMO_PARAM));
  const setParam = (key: string, value: string | null) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev);
        if (value) params.set(key, value);
        else params.delete(key);
        return params;
      },
      { replace: true },
    );
  // The scope is in the URL (`?state=`): the command center opens the list on a status, a saved view
  // (CasesViewsPill) sets it; absent or unknown, it is the open cases.
  const scope = readCaseScope(searchParams.get("state"));
  const toggles = readCaseToggles(searchParams.get(CASE_TOGGLES_PARAM));
  const [selected, setSelected] = useState<string[]>([]);
  const setScope = (next: CaseScope) => {
    setParam("state", next === "open" ? null : next);
    setSelected([]);
  };
  const flipToggle = (key: CaseToggle) => {
    const next = toggles.includes(key) ? toggles.filter((t) => t !== key) : [...toggles, key];
    setParam(CASE_TOGGLES_PARAM, writeCaseToggles(next) || null);
    setSelected([]);
  };
  // "Clear all filters" clears the toggles with the table's search and column filters; the scope and sort stay.
  const clearAll = () => {
    setSearchParams((prev) => clearFilterParams(prev, [CASE_TOGGLES_PARAM], CASES_TABLE_URL_KEY), { replace: true });
    setSelected([]);
  };
  // The grouping is in the URL too (`?c_group=`), so a link keeps it.
  const groupKey = readCaseGroupBy(searchParams.get("c_group"));
  const setGroupKey = (next: CaseGroupBy) => setParam("c_group", next === "none" ? null : next);
  // The view is the path (`/ctem/cases/kanban`, #10203), the query kept; the Kanban lays its
  // columns out by phase when grouped by phase.
  const location = useLocation();
  const navigate = useNavigate();
  const view = readCaseView(location.pathname);
  const setView = (next: CaseView) => navigate({ pathname: caseViewPath(next), search: location.search });
  const kanbanBy = groupKey === "phase" ? "phase" : "state";

  // #6141: the server filters, searches, sorts, groups, counts and pages the list (its URL keys are the
  // query): one request of the page shown, never every case the caller sees (ctem.one: 1,328 cases in 7
  // parallel pages of about 460 KB to show 25). The Kanban reads one page of CTEM_CASES_PAGE.
  const table = readTableState(searchParams, CASES_TABLE_URL_KEY, {
    sort: CASES_DEFAULT_SORT,
    pageSize: storedPageSize(CASES_STORAGE_KEY, CASES_PAGE_SIZE),
  });
  const grouped = groupKey !== "none" && view !== "kanban";
  const listQuery: CtemCasesListQuery = {
    scope,
    toggles,
    filters: table.filters,
    q: table.search,
    sort: table.sort,
    group: grouped ? groupKey : null,
    includeDemo: showDemo,
    // The Kanban holds one page; the server counts every match per column for its headers (UX r1 B1 on #6147).
    columns: view === "kanban" ? kanbanBy : null,
  };
  // A column cut short links to the list filtered on that status or phase, the rest of the state kept.
  const kanbanColumnHref = (key: string): string | null => {
    if (!key) return null;
    const next = new URLSearchParams(location.search);
    const filterKey = `${CASES_TABLE_URL_KEY}f_${kanbanBy === "phase" ? "phase" : "status"}`;
    next.delete(filterKey);
    next.delete(`${CASES_TABLE_URL_KEY}page`);
    next.append(filterKey, key);
    return `${caseViewPath("list")}?${next.toString()}`;
  };
  const page = view === "kanban" ? { offset: 0, limit: CTEM_CASES_PAGE } : { offset: table.page * table.pageSize, limit: table.pageSize };
  const { data, isLoading, isError, refetch } = useCtemCasesListPage(listQuery, page);
  const cases = useMemo(() => data?.cases ?? [], [data]);
  const now = useNow();
  const meId = me?.id ?? null;
  // Owners, and the people a case waiting for decision waits on (a user id the loop wrote on its gate).
  const ownerIds = useMemo(
    () => [...new Set(cases.flatMap((c) => [c.owner_user_id, c.waiting_on?.by ?? null]).filter((id): id is string => Boolean(id) && UUID.test(id ?? "")))],
    [cases],
  );
  const { data: owners } = useUserDirectoryByIds(ownerIds);
  const ownerName = (id: string | null) => (id ? (owners?.find((o) => o.id === id)?.full_name ?? null) : null);
  // The team owning a case (#2577, by hand since #5246), alone in the Owner column (#5271).
  const { data: groups } = useGroups();
  const teamName = (id: string | null | undefined) => (id ? (groups?.find((g) => g.id === id)?.name ?? null) : null);
  // "Mine" (#5271): the server keeps the cases I own and those of a team I manage or belong to (#6141).

  // A product that could not be read never yields the all-clear sentence (#12139).
  const empty = useCasesEmptyLabel(data?.details_unavailable, data?.details_unavailable_reasons);
  // #1951: while case opening is off, the empty list adds one muted line under its usual sentence.
  const { data: opening } = useCtemCaseOpening();
  const paused = opening?.on === false;
  // The chips count over every case of the caller, as the server answers them with the page.
  const countOf = (chip: CaseScopeChip | CaseToggle) => data?.chip_counts?.[chip];
  // The server orders the groups and counts each over every page (#6141); the table draws their headers.
  const groupBy: DataTableGroupBy<CtemCaseSummary> | undefined = grouped
    ? {
        value: (c) => caseGroupValue(groupKey, c),
        label: (value) =>
          groupKey === "owner"
            ? value
              ? (groups?.find((g) => g.id === value)?.name ?? owners?.find((o) => o.id === value)?.full_name ?? t_i18n("Unknown user"))
              : t_i18n("Unassigned")
            : t_i18n(caseGroupLabel(groupKey, value)),
      }
    : undefined;

  const DAY_MS = 24 * 3600 * 1000;
  const ageDays = (c: CtemCaseSummary) => {
    const opened = caseOpenedAt(c);
    return opened ? Math.max(0, Math.floor((now - Date.parse(opened)) / DAY_MS)) : null;
  };

  const columns: DataTableColumn<CtemCaseSummary>[] = [
    {
      // Critical first on one click (#1503); the default sort is Last change, newest first (#4192).
      key: "priority",
      header: "Priority",
      cell: (c) => <CasePriorityChip priority={c.priority} />,
      sortValue: (c) => CASE_PRIORITY_RANK[c.priority],
      csv: (c) => c.priority,
      firstSort: "desc",
    },
    {
      key: "fix",
      header: "Fix",
      // The title gives way first at 1080 so the State chip is never cut and the
      // table never scrolls (#865 prod retest D2; UX round 1 on #897, B1).
      // 22rem at 1280 and up keeps every default column inside the container at 1728 in FR
      // (prod retest of #1182, gap ctem-cases-fr-columns-overflow).
      // A demo copy reads exactly like a live case: no mark on its row (#3528).
      // 13rem below 1280 leaves room for Last change, the default sort column, at 1080 in FR (UX round 1 on #4198, B1).
      // An open case whose running version is not read says so beside its fix (#2004, #2731, #6705). The marker takes
      // its room from the title, never from the table: the row adds no width past the sizer, so nothing scrolls.
      cell: (c) =>
        hasCaseVersionChip(c) ? (
          <span className="block">
            <span aria-hidden className="block h-0 w-[13rem] min-[1280px]:w-[18rem]" />
            <span className="flex w-0 min-w-full items-center gap-2">
              <TruncatedText text={c.title} className="min-w-0 font-medium" />
              <span className="inline-flex shrink-0">
                <CaseVersionChip facts={c} />
              </span>
            </span>
          </span>
        ) : (
          <TruncatedText text={c.title} className="max-w-[13rem] min-[1280px]:max-w-[22rem] font-medium" />
        ),
      sortValue: (c) => c.title.toLowerCase(),
      csv: (c) => c.title,
    },
    {
      key: "issues",
      header: "Issues",
      align: "right",
      hint: t_i18n("Open issues the fix closes. Issues you cannot see in their source product are counted as restricted."),
      cell: (c) => (
        <span className="whitespace-nowrap">
          {formatCount(intl.locale, c.open_issue_count)}
          {c.restricted_count > 0 && (
            <span className="ml-1 text-default-secondary">
              ({t_i18n("{count, plural, one {# restricted} other {# restricted}}", { count: c.restricted_count })})
            </span>
          )}
        </span>
      ),
      sortValue: (c) => c.open_issue_count,
      csv: (c) => c.open_issue_count,
      firstSort: "desc",
      // Off by default at every width so the
      // default columns fit at 1728 in FR and ES (UX round 1 on #1243, B1);
      // the Columns picker brings it back.
      hideBelow: "6xl",
      hideable: true,
      defaultHidden: true,
    },
    {
      key: "primary_assets",
      header: "Primary assets",
      align: "right",
      // #2635: inferred primary assets are said as inferred, never a bare 0.
      cell: (c) => primaryAssetsCell(c, t_i18n, (n) => formatCount(intl.locale, n)),
      sortValue: (c) => c.primary_asset_count,
      csv: (c) => c.primary_asset_count,
      firstSort: "desc",
      hideBelow: "6xl",
      hideable: true,
    },
    {
      key: "kev",
      header: "KEV",
      align: "right",
      cell: (c) => formatCount(intl.locale, c.kev_count),
      sortValue: (c) => c.kev_count,
      csv: (c) => c.kev_count,
      firstSort: "desc",
      hideBelow: "6xl",
      hideable: true,
    },
    {
      key: "assets",
      header: "Assets",
      align: "right",
      cell: (c) => <CaseAssetsCell kase={c} />,
      sortValue: caseAssetsSort,
      csv: (c) => c.asset_count,
      firstSort: "desc",
      // Steps aside at 1728 with KEV and Created: on a list of mixed priorities and statuses the default columns
      // must fit in FR and ES (UX round 1 on #7242, B1; pinned in cases-columns.test.ts).
      hideBelow: "9xl",
      hideable: true,
    },
    { key: "open_assets", header: "Assets still open", cell: () => null, csv: openCaseAssets, exportOnly: true },
    {
      key: "signals",
      header: "Signals",
      align: "right",
      hint: t_i18n("Signals that opened or joined the case."),
      cell: (c) => formatCount(intl.locale, c.signal_count ?? 0),
      sortValue: (c) => c.signal_count ?? 0,
      csv: (c) => c.signal_count ?? 0,
      firstSort: "desc",
      // Off by default so every default column fits at 1728 and 1080 (UX round 1 on #1182, B1);
      // the Columns picker brings it back.
      hideBelow: "6xl",
      hideable: true,
      defaultHidden: true,
    },
    {
      key: "owner",
      header: "CTEM owner",
      cell: (c) => (
        <span className="flex max-w-[10rem] min-w-0">
          <CaseOwner name={ownerName(c.owner_user_id)} team={teamName(c.owner_group_id)} />
        </span>
      ),
      sortValue: (c) => (teamName(c.owner_group_id) ?? ownerName(c.owner_user_id) ?? "").toLowerCase(),
      csv: (c) => teamName(c.owner_group_id) ?? ownerName(c.owner_user_id) ?? "",
      hideBelow: "6xl",
      hideable: true,
    },
    {
      key: "due",
      header: "Due",
      cell: (c) =>
        c.due_at ? (
          <span className="whitespace-nowrap">{intl.formatDate(c.due_at, { day: "numeric", month: "short" })}</span>
        ) : (
          <span className="text-default-secondary">-</span>
        ),
      sortValue: (c) => c.due_at ?? "",
      csv: (c) => c.due_at ?? "",
      // Steps aside below 6xl so Last change, the default sort column, keeps its arrow on screen (UX round 1 on #4198, B1).
      hideBelow: "6xl",
      hideable: true,
    },
    {
      key: "created",
      header: "Created",
      cell: (c) => <DateTimeCell value={caseOpenedAt(c)} />,
      sortValue: (c) => caseOpenedAt(c) ?? "",
      csv: (c) => caseOpenedAt(c) ?? "",
      hideBelow: "6xl",
      hideable: true,
    },
    {
      key: "age",
      header: "Age",
      align: "right",
      cell: (c) => {
        const days = ageDays(c);
        return days === null ? "-" : <span className="whitespace-nowrap">{t_i18n("{days, plural, one {# day} other {# days}}", { days })}</span>;
      },
      sortValue: (c) => ageDays(c) ?? -1,
      csv: (c) => ageDays(c) ?? "",
      firstSort: "desc",
      // Created already says it (UX round 1 on #1182, B1 and A2): off by default, never below 6xl.
      hideBelow: "6xl",
      hideable: true,
      defaultHidden: true,
    },
    {
      key: "last_change",
      header: "Last change",
      cell: (c) => <DateTimeCell value={c.updated_at ?? c.state_since} />,
      sortValue: (c) => c.updated_at ?? c.state_since ?? "",
      csv: (c) => c.updated_at ?? c.state_since ?? "",
      firstSort: "desc",
      // The default sort column stays visible at every width, so the order always shows its arrow
      // (UX round 1 on #4198, B1): no hideBelow here.
      hideable: true,
    },
    {
      key: "state",
      header: "Status",
      // The chip sets the width (never cut, never a fixed 14rem that scrolls the
      // table at 1080 in FR): UX round 1 on #897, B1.
      className: "whitespace-nowrap",
      cell: (c) => <CaseStateChip state={c.state} />,
      sortValue: (c) => CTEM_CASE_STATES.indexOf(c.state),
      csv: (c) => c.state,
    },
    {
      // Who a case waiting for decision waits on, and since when (#1503): the gate the loop parked it on.
      key: "waits_on",
      header: "Waits on",
      cell: (c) => {
        const wait = c.state === "waiting_decision" ? c.waiting_on : null;
        // A case waiting on an agent read says the read, never a person (#4849): no decision is owed for it.
        if (!wait && caseEvidenceRead(c)) return <CaseEvidenceReadCell c={c} />;
        // A case the loop deferred says when it looks again and for what (#4309): its armed loop reminder.
        if (!wait && caseNextCheck(c)) return <CaseNextCheckCell c={c} />;
        // An open case the sweep found waiting on nobody says so (#1736): no gate, no reminder, nothing moved it since.
        if (!wait && isStalledCase(c) && c.stalled_since) {
          return (
            <span className="block max-w-[14rem] text-feedback-warning-primary" data-testid="ctem-case-waits-on-nobody">
              <TruncatedText text={t_i18n("Nobody, since {date}", { date: intl.formatDate(c.stalled_since, { day: "numeric", month: "short" }) })} />
            </span>
          );
        }
        // A New case waiting in the catch-up backlog says its place, or that its asks are spent (#2811).
        const catchUp = wait ? null : caseCatchUp(c);
        const catchUpLabel = catchUp ? caseCatchUpLabel(catchUp, t_i18n) : null;
        if (catchUp && catchUpLabel) {
          return <CatchUpCell reading={catchUp} label={catchUpLabel} hint={caseCatchUpHint(catchUp, t_i18n)} />;
        }
        if (!wait) return <span className="text-default-secondary">-</span>;
        // Never the raw `by`: a person by name, a role or policy in words, else "a person" (UX r1 B3 on #1515).
        const who = caseWaitWhoLabel(caseWaitWho(wait.by, ownerName), t_i18n);
        return (
          <span className="block max-w-[14rem]">
            <TruncatedText
              text={wait.since ? t_i18n("{who}, since {date}", { who, date: intl.formatDate(wait.since, { day: "numeric", month: "short" }) }) : who}
            />
          </span>
        );
      },
      sortValue: (c) =>
        c.state === "waiting_decision"
          ? (c.waiting_on?.since ?? "")
          : caseEvidenceRead(c)
            ? (caseEvidenceRead(c)?.next_try_at ?? "")
            : caseNextCheck(c)
            ? (caseNextCheck(c)?.due_at ?? "")
            : isStalledCase(c)
              ? (c.stalled_since ?? "")
              : caseCatchUpSort(caseCatchUp(c)),
      csv: (c) =>
        c.state === "waiting_decision" && c.waiting_on
          ? caseWaitWhoLabel(caseWaitWho(c.waiting_on.by, ownerName), t_i18n)
          : caseEvidenceRead(c)
            ? `agent read ${caseEvidenceRead(c)?.agent ?? ""}`.trim()
            : caseNextCheck(c)
            ? `time ${caseNextCheck(c)?.due_at ?? ""}`
            : isStalledCase(c)
              ? "nobody"
              : caseCatchUpCsv(caseCatchUp(c)),
      hideBelow: "6xl",
      hideable: true,
    },
  ];

  return (
    <div className="space-y-6">
      {/* The app's standard list header (#1367, Sam 23 Nov 2026: no band with a surface and a border): the
          definition behind the "i", no refresh button (cases recompute by themselves, dev-docs/ctem-cases.md
          s.4.3). Top right, Configuration (#5131, Sam 12 Dec 2026), drawn as the Inventory's, for every reader:
          the page reads read-only without the administrator right. The "Updated ..." line is gone; a product
          that did not answer is still said below the header. */}
      <ListPageHeader
        title={t_i18n("Cases")}
        info={t_i18n("Open issues grouped by the fix that closes them. You see the cases holding at least one issue you can see in OpenCTI or OpenAEV.")}
        infoLabel={t_i18n("About cases")}
        actions={
          <>
            <PageHeaderLinkButton to={ACCEPTED_RISKS_PATH} testId="ctem-cases-accepted-risks-open" icon="circle-check" label={t_i18n("Accepted risks")} />
            <PageConfigurationButton to={CASES_CONFIGURATION_PATH} testId="ctem-cases-configuration-open" />
          </>
        }
      />
      <CasesFreshness freshness={data?.freshness} />

      {/* The scope is one choice among four: the shared SegmentedFilter radio, as Signals draws its
          state scope (UX r1 B1 on #1515); the toggles beside it combine, as pressed chips. */}
      <div className="flex flex-wrap items-center gap-3" data-testid="ctem-cases-quick-filters">
        <SegmentedFilter<CaseScopeChip>
          selection="radio"
          overflow="menu"
          ariaLabel={t_i18n("Cases shown")}
          testId="ctem-cases-scope"
          value={(CASE_SCOPES as readonly string[]).includes(scope) ? (scope as CaseScopeChip) : ("" as CaseScopeChip)}
          onChange={setScope}
          options={CASE_SCOPES.map((key) => ({ key, label: CASE_QUICK_FILTER_LABEL[key], count: countOf(key), countPending: !data }))}
        />
        <QuickFilterChips<CaseToggle>
          testId="ctem-cases-toggles"
          label={t_i18n("Narrow the cases")}
          toggles={CASE_TOGGLES.map((key) => ({ key, label: t_i18n(CASE_QUICK_FILTER_LABEL[key]), count: countOf(key) }))}
          active={toggles}
          onToggle={flipToggle}
        />
      </div>

      <DataTable
        rows={cases}
        columns={columns}
        server={{ total: data?.total ?? cases.length, groupCounts: grouped ? data?.group_counts : undefined }}
        facetCounts={data?.facet_counts}
        exportRows={() => readEveryListCase(listQuery)}
        rowKey={(c) => c.id}
        rowHref={(c) => `/ctem/cases/${c.id}`}
        // A CTEM viewer has no bulk action, so no row selection either (#5130).
        selection={
          ctemRights.decide
            ? {
                selected,
                onChange: setSelected,
                actions: (
                  <>
                    <CasesBulkActions
                      cases={cases.filter((c) => selected.includes(c.id))}
                      onDone={() => setSelected([])}
                    />
                    {/* Administrators only (#1723): the component draws nothing for anyone else. */}
                    <CasesDeleteAction caseIds={selected} onDone={() => setSelected([])} />
                  </>
                ),
              }
            : undefined
        }
        // The row's Delete is an administrator's (#1723): no actions column for anyone else.
        rowActions={isAdmin ? (c) => <CasesDeleteAction row caseIds={[c.id]} onDone={() => setSelected((s) => s.filter((id) => id !== c.id))} /> : undefined}
        rowActionsWidth={48}
        groupBy={groupBy}
        view={{ value: view, onChange: (mode) => setView(mode === "kanban" ? "kanban" : "list"), modes: ["list", "kanban"] }}
        // The Kanban draws every row the filters keep, never one page of them.
        paginate={view !== "kanban"}
        renderGrid={
          view === "kanban"
            ? (shown) => (
                <CasesKanban
                  cases={shown}
                  by={kanbanBy}
                  now={now}
                  meId={meId}
                  ownerName={ownerName}
                  teamName={teamName}
                  counts={data?.column_counts}
                  columnHref={kanbanColumnHref}
                />
              )
            : undefined
        }
        toolbar={
          <>
            <CasesGroupByPill value={groupKey} onChange={setGroupKey} />
            <CasesViewsPill />
            {/* #1951: administrators only, at the toolbar's 32 px like Group by and Views. */}
            <CaseOpeningSwitch />
          </>
        }
        defaultSort={CASES_DEFAULT_SORT}
        defaultPageSize={CASES_PAGE_SIZE}
        searchPlaceholder={t_i18n("Search fix, product or version")}
        filtersInPill
        // Facets in columns with counts, active filters as chips (#2556): fits 1080p, no inner scroller.
        facetGrid
        filters={[
          {
            // One status among the eight (#1503), beside the scope chips: the Kanban's columns, as a filter.
            key: "status",
            label: "Status",
            values: (c) => [c.state],
            options: CTEM_CASE_STATES.map((s) => ({ value: s, label: t_i18n(CASE_STATE_LABEL[s]) })),
            // Ordinal scale: the lifecycle order, new to accepted risk, never alphabetical.
            ordered: true,
          },
          {
            // The command center and the stage pages link here (`c_f_phase`, #1621): the open cases of one phase.
            key: "phase",
            label: "CTEM phase",
            values: (c) => (c.phase ? [c.phase] : []),
            options: CTEM_STAGE_KEYS.map((k) => ({ value: k, label: t_i18n(CTEM_STAGE_CONFIG[k].label) })),
            // Ordinal scale: the CTEM lifecycle order, scoping to remediation, never alphabetical.
            ordered: true,
          },
          {
            key: "priority",
            label: "Priority",
            values: (c) => [c.priority],
            options: (["critical", "high", "medium", "low"] as const).map((p) => ({ value: p, label: t_i18n(CASE_PRIORITY_LABEL[p]) })),
            // Ordinal scale: critical to low, never alphabetical (#12289).
            ordered: true,
          },
          {
            // How the case came to be (#1723): "Legacy" keeps the cases a source read before signals built.
            key: "opened_by",
            label: "Opened by",
            values: (c) => (c.opened_by ? [c.opened_by] : []),
            options: CASE_OPENED_BY.map((o) => ({ value: o, label: t_i18n(CASE_OPENED_BY_LABEL[o]) })),
          },
          {
            // The type of the signals behind the case (#2556); "No signal" keeps split and legacy cases reachable.
            key: "signal_type",
            label: "Signal type",
            values: (c) => caseSignalTypes(c),
            options: caseSignalTypeOptions(t_i18n, data?.signal_types, t_i18n("No signal")),
            // Ordinal: the CTEM trigger model's order (path 1 first), "No signal" last.
            ordered: true,
          },
          {
            key: "owner",
            label: "CTEM owner",
            // A team-owned case is assigned (#5271), as the Unassigned quick filter reads it.
            values: (c) => [c.owner_user_id || c.owner_group_id ? "assigned" : "unassigned"],
            options: [
              { value: "assigned", label: t_i18n("Assigned") },
              { value: "unassigned", label: t_i18n("Unassigned") },
            ],
          },
          {
            // The command center row links here (`c_f_due`): one definition of overdue and expiring (cases-due).
            key: "due",
            label: "Due",
            values: (c) => caseDueFlags(c, now),
            options: [
              { value: "overdue", label: t_i18n("Overdue") },
              { value: "expiring", label: t_i18n("Accepted risk expiring") },
            ],
          },
          {
            // Whom an open case waits on (#1736): a person (a gate of the loop), time (an armed loop reminder, #4309)
            // or nobody (the sweep found it stalled).
            key: "waits_on",
            label: "Waits on",
            values: (c) => caseWaitFacet(c),
            options: [
              { value: "person", label: t_i18n("A person") },
              { value: "time", label: t_i18n("A scheduled check (case filter)") },
              { value: "nobody", label: t_i18n("Stalled (case filter)") },
            ],
          },
          {
            key: "primary_assets",
            label: "Primary assets",
            // Null is unknown for this reader: in neither option, never "No primary asset".
            values: (c) => (c.primary_asset_count == null ? [] : [c.primary_asset_count > 0 ? "yes" : "no"]),
            options: [
              { value: "yes", label: t_i18n("Touches a primary asset") },
              { value: "no", label: t_i18n("No primary asset") },
            ],
          },
          {
            key: "kev",
            label: "KEV",
            values: (c) => (c.kev_count == null ? [] : [c.kev_count > 0 ? "yes" : "no"]),
            options: [
              { value: "yes", label: t_i18n("Has a KEV issue") },
              { value: "no", label: t_i18n("No KEV issue") },
            ],
          },
          {
            // A case opened 3 days ago is in the last 7, 30 and 90 days (cases-created-range).
            key: "created",
            label: "Created",
            values: (c) => caseCreatedRanges(c, now),
            options: CASE_CREATED_RANGES.map((r) => ({ value: r, label: t_i18n(CASE_CREATED_RANGE_LABEL[r]) })),
            // Ordinal scale: the most recent range first, never alphabetical.
            ordered: true,
          },
        ]}
        exportName="ctem-cases"
        urlKey={CASES_TABLE_URL_KEY}
        toolbarFilterActive={toggles.length > 0}
        onClearAll={clearAll}
        storageKey={CASES_STORAGE_KEY}
        isLoading={isLoading && !data}
        isError={isError}
        onRetry={() => void refetch()}
        emptyLabel={empty.label}
        emptyContent={paused ? <CaseOpeningOffEmptyState label={empty.label} /> : undefined}
        noResultsLabel={t_i18n("No case matches these filters")}
        rowTestId="ctem-cases-row"
      />
    </div>
  );
}
