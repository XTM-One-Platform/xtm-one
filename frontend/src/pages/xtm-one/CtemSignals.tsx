// SPDX-License-Identifier: Apache-2.0

/**
 * The Signals page `/ctem/signals` (#1263): the signals of the exposure
 * management loop. A row of the CTEM menu group between Cases and Inventory
 * (Sam, 23 Nov 2026, #1401), titled with the app's standard list header like
 * Cases, no back link; also reached from the command center (the key row
 * counters, the signal sources button, the activity feed), a case's
 * "Opened by" and the Discovery stage.
 *
 * No tabs (#1519, the Inventory Configuration pattern of #1476 and Platform Health's
 * settings button): the header carries a secondary "Configuration" button top
 * right with a status dot (#4640), which opens the signals configuration as a
 * page of its own, `/ctem/signals/configuration/<tab>` (SignalsConfiguration:
 * Sources, Paths, Destinations), with "Back to Signals" first.
 *
 * Signals: the state filter carries the API's counts (the key row's), the
 * trigger path filter is read by the server, the table searches, sorts, pages
 * and exports what the server answered. A row opens its loop trace as a
 * section of the page (`?signal=<id>`), never a modal.
 *
 * Above the list, the summary strip (SignalsSummaryStrip): signals in 30 days,
 * unmatched, the signals with a case and the trigger paths connected with the sources'
 * logos, so the page never reads empty (Sam, 22 Nov 2026).
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, Navigate, useLocation, useParams, useSearchParams } from "react-router-dom";
import { Alert, Icon, type IconName } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { DataTable, TOOLBAR_CONTROL_HEIGHT, type DataTableColumn } from "@/components/ui/data-table";
import { OverflowMenu, type OverflowMenuItem } from "@/components/ui/overflow-menu";
import { useToast } from "@/components/ui/toast";
import { cn } from "@/lib/utils";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { SourceBadge, SourceMark, sourceKeys } from "@/components/ui/source-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useAuth } from "@/hooks/useAuth";
import { useCompactToolbar, useMediaQuery } from "@/hooks/useCompactToolbar";
import { useCtemRights } from "@/hooks/useCtemRights";
import { Tip } from "@/components/ui/tooltip";
import {
  CTEM_SIGNAL_FILTER_STATES,
  isSignalStageView,
  readEverySignal,
  signalCountsTotal,
  signalFilterMembers,
  signalShownState,
  useAddCtemSignalsToInventory,
  useCtemSignalPage,
  useTriageCtemSignals,
  type CtemSignalTriage,
  type CtemSignalTriageAction,
  useCtemSignalPaths,
  useExposureIntake,
  type CtemSignal,
  type CtemSignalFilterState,
} from "@/hooks/api/useCtemSignalsApi";
import { ExactCount } from "@/components/ui/exact-count";
import { FilterClearButton } from "@/components/ui/filter-pill";
import { readTableState, storedPageSize } from "@/lib/data-table-state";
import { useFormatter } from "@/i18n";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { PageConfigurationButton } from "@/components/ui/page-configuration-button";
import { OpenCaseFromSignalsDialog } from "./ctem/OpenCaseDialog";
import { DecisionReason, decisionSentence, SIGNAL_STATE_LABEL } from "./ctem/loop/DecisionReason";
import { heldUntilRestored } from "./ctem/loop/held-decision";
import { configurationHref, configurationStatus } from "./ctem/loop/signals-configuration";
import { SignalsPurgeAction } from "./ctem/loop/SignalsPurgeAction";
import { signalProviderName } from "./ctem/loop/SignalLoopTrace";
import { LoopTraceSheet } from "./ctem/loop/LoopTraceSheet";
import { SignalsSummaryStrip } from "./ctem/loop/SignalsSummaryStrip";
import { connectedCount, LENS_ICON, PATH_ICON } from "./ctem/loop/signal-sources";
import { SIGNALS_NARROW_QUERY, SIGNALS_WIDE_QUERY, signalLensLabel, signalPathColumnWidth, signalSubjectText } from "./ctem/loop/signal-row-subject";
import { readSignalsView, SIGNALS_PARAMS, SIGNALS_TABLE_URL_KEY, selectAllScope } from "./ctem/loop/signals-route";

type StateFilter = CtemSignalFilterState | "all";

/** The table's default page size and its per-user storage key: the server answers that many rows (#3158). */
const PAGE_SIZE = 25;
const STORAGE_KEY = "ctem-signals";
const DEFAULT_SORT = { key: "first_seen", direction: "desc" } as const;

/**
 * Column widths of the fixed layout (UX r1 B2 on #1272): the six columns fit the table's
 * 844 px at a 1080 px window, en and fr, without a sideways scroll; "Signal" takes what is
 * left. "Case" steps aside under the 6xl container width (back from the Columns pill).
 * "Signal type" follows the window (signalPathColumnWidth, #4439).
 */
const COLUMN_WIDTH = { lens: 104, source: 130, state: 220, firstSeen: 140, case: 104 } as const;

export default function CtemSignals() {
  const { tab } = useParams();
  const { search } = useLocation();
  // The configuration is a page of its own (#4640, the signal sources page of #1519 before it): any other
  // segment under /ctem/signals reads as the list. The former /ctem/signals/sources opens its Paths tab.
  if (tab === "configuration") return <Navigate to={configurationHref("overview", search)} replace />;
  if (tab === "sources") return <Navigate to={configurationHref("paths", search)} replace />;
  return <SignalsListPage />;
}

/** The status dot of the Configuration button (#4640): red on an error, amber when a webhook waits. @i18n-keys */
const CONFIGURATION_STATUS_TIP = {
  error: "A source or a trigger path is in error",
  attention: "A webhook waits for its secret",
} as const;

/**
 * The signals list (#1519: no tabs): the standard list header with Sources as its secondary action top
 * right (like Platform Health's settings and the Inventory Configuration button), the summary strip, the list.
 */
function SignalsListPage() {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const { data: pathData } = useCtemSignalPaths();
  const { data: intake } = useExposureIntake(isAdmin);
  const paths = pathData?.paths ?? [];
  const status = configurationStatus(paths, intake?.integrations ?? []);
  return (
    <div className="space-y-6" data-testid="ctem-signals-page">
      <ListPageHeader
        title={t_i18n("Signals")}
        info={t_i18n("The changes in exposure that start the exposure management loop, where they come from, and what the loop decided for each.")}
        infoLabel={t_i18n("About signals")}
        actions={
          // Same audience as the page: a reader sees the sources too, each Connect is gated in the panel.
          // The purge (#2528) is icon-only and administrators only, after the labelled action (13.af).
          <>
          <PageConfigurationButton
            to={configurationHref()}
            testId="ctem-signals-configuration"
            status={
              status !== "none" && (
                <Tip content={t_i18n(CONFIGURATION_STATUS_TIP[status])}>
                  <span
                    role="img"
                    aria-label={t_i18n(CONFIGURATION_STATUS_TIP[status])}
                    className={cn("size-2 shrink-0 rounded-full", status === "error" ? "bg-feedback-error-primary" : "bg-feedback-warning-primary")}
                    data-testid="ctem-signals-configuration-status"
                    data-status={status}
                  />
                </Tip>
              )
            }
          />
          <SignalsPurgeAction />
          </>
        }
      />
      <SignalsSummaryStrip />
      <SignalsTab />
    </div>
  );
}


/**
 * The type of a bulk action button: the toolbar's compact 12 px / 500, like Filters and Columns.
 * `content-compact` alone loses to the design system Button's own decomposed
 * `text-content-button font-semibold` (14 px / 600), so the decomposed compact utilities
 * replace them through tailwind-merge (UX round 2 on #1521, B1).
 */
const BULK_BUTTON_TYPE = "px-2 font-content-compact text-content-compact leading-content-compact tracking-content-compact font-medium";

/** The home funnel stage a Signals link may name (#4492). @i18n-keys */
const STAGE_VIEW_LABEL = { in_scope: "In scope", validated: "Validated" } as const;

function SignalsTab() {
  const { t_i18n, intl } = useFormatter();
  const numbers = useNumberFormat();
  const [params, setParams] = useSearchParams();
  const view = readSignalsView(params);
  const { data: pathData } = useCtemSignalPaths();
  const paths = pathData?.paths ?? [];
  // #3158: the server pages, filters, searches and sorts the table (its URL keys are the query), and
  // answers the facet counts with the page, so the Filters panel is complete at first paint. One page
  // of compact rows (no decision record) instead of every signal of the state, re-read on each frame.
  const table = readTableState(params, SIGNALS_TABLE_URL_KEY, { sort: DEFAULT_SORT, pageSize: storedPageSize(STORAGE_KEY, PAGE_SIZE) });
  const pageQuery = {
    state: view.state,
    recordedSince: view.recordedSince,
    triggerPaths: table.filters.path ?? [],
    sources: table.filters.source ?? [],
    q: table.search,
    sort: table.sort,
  };
  const { data, isLoading, isError, refetch } = useCtemSignalPage({ ...pageQuery, offset: table.page * table.pageSize, limit: table.pageSize });
  const facets = data?.facets;
  // The state tabs keep the counts of every signal (the table's own filters never narrow them).
  const counts = facets?.state;
  // #4241: "All" holds the signals of closed cases too; the case_opened tab counts open cases only and
  // the case_closed tab the rest, so the tabs add up to All (UX r1 B1 on #4262).
  const all = counts ? signalCountsTotal(counts) : undefined;
  const signals = useMemo(() => data?.signals ?? [], [data]);
  const anyConnected = connectedCount(paths) > 0;

  // Triage (#1505): the selected rows, or every signal of the state filter, dismissed,
  // restored or checked again in one call. A signal that opened a case cannot be selected.
  const { toast } = useToast();
  const triage = useTriageCtemSignals();
  const addToInventory = useAddCtemSignalsToInventory();
  const { isAdmin } = useAuth();
  const { decide } = useCtemRights();
  // The signals a person opens cases from (#7337): the rows picked, never every signal of a filter.
  const [openingFrom, setOpeningFrom] = useState<string[] | null>(null);
  const busy = triage.isPending || addToInventory.isPending;
  const [selected, setSelected] = useState<string[]>([]);
  const [allMatching, setAllMatching] = useState(false);
  // "Select all" covers what the table shows (review on #1521): the state and at most one trigger
  // path, both read by the server; a search or a source filter offers no "select all".
  const scope = selectAllScope(params);
  const scopeKey = JSON.stringify(scope);
  // Under that scope the server's total is every signal "select all" reaches (the state and one path).
  const stateTotal = view.state && data && scope ? data.total : 0;
  // A signal of a case (open or closed, #4241) is never triaged, so the case_closed view offers no "select all".
  // A funnel stage view or a recorded-since window (#4492) is no triage filter either: the selection stays by row.
  const triageState = view.state && view.state !== "case_closed" && !isSignalStageView(view.state) && !view.recordedSince ? view.state : null;
  const matchingFilter = triageState && scope ? { state: triageState, ...scope } : null;
  useEffect(() => {
    setSelected([]);
    setAllMatching(false);
  }, [view.state, view.recordedSince, scopeKey]);
  const selectedRows = signals.filter((s) => selected.includes(s.id));
  const anyDismissed = selectedRows.some((s) => heldUntilRestored(s.decision));
  const anyOpen = allMatching ? view.state !== "discarded" : selectedRows.some((s) => !heldUntilRestored(s.decision));
  const runTriage = (action: CtemSignalTriageAction) => {
    const body: CtemSignalTriage = allMatching && matchingFilter ? { action, filter: matchingFilter } : { action, ids: selected };
    triage.mutate(body, {
      onSuccess: (result) => {
        setSelected([]);
        setAllMatching(false);
        const count = action === "recheck" ? result.matched - (result.counts.skipped ?? 0) : (result.counts.changed ?? 0);
        // Nothing changed is never a success (UX round 1 on #1521, B2): it says so, neutral.
        if (count <= 0) {
          toast({ title: t_i18n("No signal changed"), variant: "info" });
          return;
        }
        const title =
          action === "dismiss"
            ? t_i18n("{count, plural, one {# signal dismissed} other {# signals dismissed}}", { count })
            : action === "restore"
              ? t_i18n("{count, plural, one {# signal restored} other {# signals restored}}", { count })
              : t_i18n("{count, plural, one {# signal checked again} other {# signals checked again}}", { count });
        toast({ title, variant: "success" });
      },
      onError: () => toast({ title: t_i18n("The signals could not be updated"), variant: "error" }),
    });
  };
  // Add to inventory (#1505, administrators): only an unmatched signal has a subject to declare.
  const compactToolbar = useCompactToolbar();
  // #4439 (UX r1 on #4449): under the 4xl table width the Lens column steps aside, so the Signal
  // cell carries the lens icon (B1) and Signal type gives width up; a wide table lets it grow (B2).
  const narrowTable = useMediaQuery(SIGNALS_NARROW_QUERY);
  const wideTable = useMediaQuery(SIGNALS_WIDE_QUERY);
  const lensIcon = (lens: string) => (LENS_ICON[lens as keyof typeof LENS_ICON] ?? "activity") as IconName;
  const anyUnmatched = allMatching ? view.state === "to_validate" : selectedRows.some((s) => s.state === "to_validate");
  const runAddToInventory = () => {
    const body = allMatching && matchingFilter ? { filter: matchingFilter } : { ids: selected };
    addToInventory.mutate(body, {
      onSuccess: (result) => {
        setSelected([]);
        setAllMatching(false);
        const added = result.added.assets.length + result.added.products.length + result.added.domains.length;
        toast({
          title: t_i18n("{count, plural, one {# entry added to the inventory} other {# entries added to the inventory}}", { count: added }),
          variant: "success",
        });
      },
      onError: () => toast({ title: t_i18n("The signals could not be updated"), variant: "error" }),
    });
  };
  const canSelectAllMatching = !!matchingFilter && !allMatching && selected.length > 0 && stateTotal > selected.length;
  // The bulk actions the selection allows, most frequent first. Check again is offered only
  // for a selection that holds a signal not dismissed: a dismissed one stays dismissed on a
  // re-check (UX round 1 on #1521, B2). Two show as toolbar buttons (one below 1440 px), the
  // rest in the shared "More actions" menu, so the toolbar keeps one 32 px row at 1080 with a
  // selection (UX rounds 1 and 2 on #1521, B1).
  const bulkActions: { id: string; label: string; glyph: "plus" | "folder-open" | "eye-off" | "refresh-cw" | "rotate-ccw"; run: () => void }[] = [
    ...(decide && !allMatching && selected.length > 0
      ? [{ id: "open-case", label: t_i18n("Open a case"), glyph: "folder-open" as const, run: () => setOpeningFrom(selected) }]
      : []),
    ...(isAdmin && anyUnmatched ? [{ id: "add-to-inventory", label: t_i18n("Add to inventory"), glyph: "plus" as const, run: runAddToInventory }] : []),
    ...(anyOpen ? [{ id: "dismiss", label: t_i18n("Dismiss signals"), glyph: "eye-off" as const, run: () => runTriage("dismiss") }] : []),
    ...(anyOpen ? [{ id: "recheck", label: t_i18n("Check again"), glyph: "refresh-cw" as const, run: () => runTriage("recheck") }] : []),
    ...(anyDismissed || (allMatching && view.state === "discarded")
      ? [{ id: "restore", label: t_i18n("Restore"), glyph: "rotate-ccw" as const, run: () => runTriage("restore") }]
      : []),
  ];
  // Below 1440 px the "select all N" link takes the one inline slot when a menu follows, so the
  // bar still fits one 32 px row at 1080 with a trigger path filter and a selection (UX round 4 on
  // #1521, B1). A lone action stays a button: a menu of one row hides it for nothing.
  const inlineCount = compactToolbar ? (canSelectAllMatching && bulkActions.length > 1 ? 0 : 1) : 2;
  const inlineActions = bulkActions.slice(0, inlineCount);
  const menuActions: OverflowMenuItem[] = bulkActions.slice(inlineCount).map((a) => ({ id: a.id, label: a.label, glyph: a.glyph, onSelect: a.run, disabled: busy }));
  const selectionActions = (
    <span className="flex flex-wrap items-center gap-2" data-testid="ctem-signals-bulk-actions">
      {canSelectAllMatching && (
        <Button
          variant="link"
          size="sm"
          className={cn(TOOLBAR_CONTROL_HEIGHT, BULK_BUTTON_TYPE)}
          title={numbers.count(stateTotal) === numbers.exactCount(stateTotal) ? undefined : numbers.exactCount(stateTotal)}
          onClick={() => setAllMatching(true)}
        >
          {t_i18n("select all {count}", { count: numbers.count(stateTotal) })}
        </Button>
      )}
      {inlineActions.map((a) => (
        <Button
          key={a.id}
          variant="outline"
          size="sm"
          className={cn(TOOLBAR_CONTROL_HEIGHT, BULK_BUTTON_TYPE)}
          disabled={busy}
          onClick={a.run}
          data-testid={`ctem-signals-${a.id}`}
        >
          <Icon name={a.glyph} size={16} aria-hidden />
          {a.label}
        </Button>
      ))}
      {menuActions.length > 0 && <OverflowMenu label={t_i18n("More actions")} items={menuActions} busy={busy} />}
    </span>
  );

  const setParam = (name: string, value: string | null) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (value) next.set(name, value);
        else next.delete(name);
        return next;
      },
      { replace: name !== SIGNALS_PARAMS.signal },
    );

  const columns: DataTableColumn<CtemSignal>[] = [
    {
      key: "subject",
      header: "Signal",
      cell: (s) => (
        <span className="flex min-w-0 items-center gap-1.5" data-signal-open={s.id === view.signal ? "" : undefined}>
          {narrowTable && (
            <Tip content={t_i18n(signalLensLabel(s.lens))}>
              <span role="img" aria-label={t_i18n(signalLensLabel(s.lens))} className="inline-flex shrink-0" data-testid="ctem-signal-lens-cue" data-lens={s.lens}>
                <Icon name={lensIcon(s.lens)} size={16} className="text-default-secondary" aria-hidden />
              </span>
            </Tip>
          )}
          <TruncatedText text={signalSubjectText(s)} className="font-medium" />
        </span>
      ),
      sortValue: (s) => (s.subject.label || s.subject.ref).toLowerCase(),
      csv: (s) => signalSubjectText(s),
    },
    {
      // #4439: the lens the signal was seen through, so a CVE's world and inside signals differ at a glance.
      key: "lens",
      header: "Lens",
      hideable: true,
      hideBelow: "4xl",
      width: COLUMN_WIDTH.lens,
      cell: (s) => (
        <span className="flex min-w-0 items-center gap-1.5" data-testid="ctem-signal-lens-cell" data-lens={s.lens}>
          <Icon name={lensIcon(s.lens)} size={16} className="shrink-0 text-default-secondary" aria-hidden />
          <TruncatedText text={t_i18n(signalLensLabel(s.lens))} />
        </span>
      ),
      sortValue: (s) => s.lens,
      csv: (s) => t_i18n(signalLensLabel(s.lens)),
    },
    {
      key: "path",
      header: "Signal type",
      hideable: true,
      width: signalPathColumnWidth(narrowTable, wideTable),
      cell: (s) => <TruncatedText text={t_i18n(s.trigger_path_label || s.trigger_path)} />,
      sortValue: (s) => s.trigger_path_label || s.trigger_path,
      csv: (s) => s.trigger_path,
    },
    {
      key: "source",
      header: "Source",
      hideable: true,
      width: COLUMN_WIDTH.source,
      cell: (s) => (
        // The shared source badge (#1357): the official emblem when one exists, then the name.
        <SourceBadge source={s.source.provider} label={signalProviderName(s.source.provider, t_i18n)} className="max-w-full" testId="ctem-signal-source-cell" markUnknown />
      ),
      sortValue: (s) => signalProviderName(s.source.provider, t_i18n),
      // The names a person reads (#4013: "Shodan, Censys"), never the stored key.
      csv: (s) => signalProviderName(s.source.provider, t_i18n),
    },
    {
      // The state and why (a discarded, watchlisted or opened signal always says why).
      key: "state",
      header: "State and why",
      width: COLUMN_WIDTH.state,
      cell: (s) => <DecisionReason state={signalShownState(s)} decision={s.decision} />,
      sortValue: (s) => CTEM_SIGNAL_FILTER_STATES.indexOf(signalShownState(s)),
      csv: (s) => `${signalShownState(s)}: ${decisionSentence(s.decision, t_i18n, (iso) => iso.slice(0, 10), { locale: intl.locale, exact: true })}`,
    },
    {
      key: "first_seen",
      header: "First seen",
      hideable: true,
      // Under the 4xl table width it steps aside with Lens (back from the Columns pill), so Signal
      // type reads whole in en/fr/es/ja at a 1080 px window (lab render of #4449 on 1ad89f18).
      hideBelow: "4xl",
      width: COLUMN_WIDTH.firstSeen,
      className: "whitespace-nowrap",
      cell: (s) => <DateTimeCell value={s.first_seen_at} />,
      sortValue: (s) => s.first_seen_at ?? "",
      csv: (s) => s.first_seen_at ?? "",
    },
    {
      // Plain text (the whole row is the target, gate 10): the loop trace the row opens links the case.
      key: "case",
      header: "Case",
      hideable: true,
      hideBelow: "6xl",
      width: COLUMN_WIDTH.case,
      className: "whitespace-nowrap",
      // #4241: a signal of a closed case reads "Case closed" (UX r1 B1 on #4262).
      cell: (s) => (
        <span className={s.case_id ? undefined : "text-default-secondary"}>
          {s.case_id ? (s.case_state === "closed" ? t_i18n("Case closed") : t_i18n("Case opened")) : t_i18n("None")}
        </span>
      ),
      sortValue: (s) => (s.case_id ? (s.case_state === "closed" ? 1 : 2) : 0),
      csv: (s) => s.case_id ?? "",
    },
  ];

  // Every source the server counts under the other filters (#3158), the most frequent first, and a
  // picked one that keeps nothing now, so it can still be cleared.
  const sourceCounts = facets?.source ?? {};
  const sources = [
    ...Object.keys(sourceCounts).sort((a, b) => (sourceCounts[b] ?? 0) - (sourceCounts[a] ?? 0) || a.localeCompare(b)),
    ...(table.filters.source ?? []).filter((s) => !(s in sourceCounts)),
  ];

  // The OpenCTI notices: since when, and how many signals wait (compact, the exact count on hover and focus).
  const waitValues = (since: string | null | undefined, count: number) => ({
    time: since ? intl.formatDate(new Date(since), { dateStyle: "medium", timeStyle: "short" }) : "-",
    count,
    shown: <ExactCount value={count} />,
  });

  // The row whose trace is open stays in view in the table's own scroller (UX r1 B1 on #1272).
  const tableBox = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!view.signal) return;
    const frame = requestAnimationFrame(() => {
      const row = tableBox.current?.querySelector<HTMLElement>("[data-signal-open]")?.closest("tr");
      row?.scrollIntoView?.({ block: "nearest" });
    });
    return () => cancelAnimationFrame(frame);
  }, [view.signal, signals.length]);

  return (
    <section ref={tableBox} className="flex flex-col gap-4" aria-label={t_i18n("Signals")}>
      <SegmentedFilter<StateFilter>
        selection="radio"
        overflow="menu"
        ariaLabel={t_i18n("Filter by state")}
        // A funnel stage view (#4492) is several states at once: no single tab is selected, the line below names it.
        value={isSignalStageView(view.state) ? ("" as StateFilter) : (view.state ?? "all")}
        onChange={(next) => setParam(SIGNALS_PARAMS.state, next === "all" ? null : next)}
        options={[
          { key: "all", label: "All", count: all, countPending: all === undefined },
          ...CTEM_SIGNAL_FILTER_STATES.map((s) => ({
            key: s as StateFilter,
            label: SIGNAL_STATE_LABEL[s],
            count: counts?.[s],
            countPending: !counts,
          })),
        ]}
      />
      {/* #6237: OpenCTI not answering is said once, here, with the signals it holds back; never on each row. */}
      {data?.opencti_wait && data.opencti_wait.count > 0 && (
        <Alert
          severity="warning"
          data-testid="ctem-signals-opencti-wait"
          title={t_i18n("OpenCTI is not answering")}
          description={intl.formatMessage(
            {
              id: "Since {time}: {count, plural, one {{shown} signal waits} other {{shown} signals wait}} in New for an OpenCTI read. They are read again until OpenCTI answers.",
              defaultMessage:
                "Since {time}: {count, plural, one {{shown} signal waits} other {{shown} signals wait}} in New for an OpenCTI read. They are read again until OpenCTI answers.",
            },
            waitValues(data.opencti_wait.since, data.opencti_wait.count),
          )}
        />
      )}
      {/* #7323: OpenCTI answers and no account can read it: never said as an outage, with where to fix it. */}
      {!!data?.opencti_wait?.no_account && (
        <Alert
          severity="warning"
          data-testid="ctem-signals-opencti-no-account"
          title={t_i18n("No account can read OpenCTI")}
          description={intl.formatMessage(
            // Only an administrator can change the Run as user: anyone else is told whom to ask.
            isAdmin
              ? {
                  id: "Since {time}: {count, plural, one {{shown} signal waits} other {{shown} signals wait}} in New. Give the Run as user of the OpenCTI source an OpenCTI account that can read its knowledge, or choose another user.",
                  defaultMessage:
                    "Since {time}: {count, plural, one {{shown} signal waits} other {{shown} signals wait}} in New. Give the Run as user of the OpenCTI source an OpenCTI account that can read its knowledge, or choose another user.",
                }
              : {
                  id: "Since {time}: {count, plural, one {{shown} signal waits} other {{shown} signals wait}} in New. Ask an administrator to give XTM One an account that can read OpenCTI.",
                  defaultMessage:
                    "Since {time}: {count, plural, one {{shown} signal waits} other {{shown} signals wait}} in New. Ask an administrator to give XTM One an account that can read OpenCTI.",
                },
            waitValues(data.opencti_wait.no_account_since, data.opencti_wait.no_account),
          )}
          action={
            isAdmin ? (
              <Button variant="outline" size="sm" asChild>
                <Link to={configurationHref("sources")}>{t_i18n("View sources")}</Link>
              </Button>
            ) : undefined
          }
        />
      )}
      {/* The trace opens in the side sheet, out of the page flow: the table stays the page's last
          block, keeps its fit-to-viewport scroller and the open row in view, and the page never
          scrolls (UX r2 B1 on #1272; an inline card above the table dropped it out of its fit mode). */}
      {/* #4492: a home figure opens the rows it counts; the view it names is said here and cleared in one click. */}
      {(isSignalStageView(view.state) || view.recordedSince) && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 content-compact text-default-secondary" data-testid="ctem-signals-funnel-view">
          {isSignalStageView(view.state) && <span>{t_i18n("Exposure funnel stage: {stage}", { stage: t_i18n(STAGE_VIEW_LABEL[view.state]) })}</span>}
          {view.recordedSince && (
            <span>{t_i18n("Recorded since {time}", { time: intl.formatDate(new Date(view.recordedSince), { dateStyle: "medium", timeStyle: "short" }) })}</span>
          )}
          <FilterClearButton
            data-testid="ctem-signals-funnel-view-clear"
            onClick={() =>
              setParams(
                (prev) => {
                  const next = new URLSearchParams(prev);
                  if (isSignalStageView(next.get(SIGNALS_PARAMS.state))) next.delete(SIGNALS_PARAMS.state);
                  next.delete(SIGNALS_PARAMS.recordedSince);
                  return next;
                },
                { replace: true },
              )
            }
          >
            {t_i18n("Clear")}
          </FilterClearButton>
        </div>
      )}
      {openingFrom && <OpenCaseFromSignalsDialog signalIds={openingFrom} onClose={() => setOpeningFrom(null)} onOpened={() => setSelected([])} />}
      <LoopTraceSheet signalId={view.signal} onClose={() => setParam(SIGNALS_PARAMS.signal, null)} />
      <DataTable
        rows={signals}
        layout="fixed"
        columns={columns}
        rowKey={(s) => s.id}
        onRowClick={(s) => setParam(SIGNALS_PARAMS.signal, s.id)}
        rowClassName={(s) => (s.id === view.signal ? "bg-elevation-hover" : undefined)}
        defaultSort={DEFAULT_SORT}
        defaultPageSize={PAGE_SIZE}
        rowLines={2}
        server={{ total: data?.total ?? 0 }}
        totalAll={view.state ? (counts ? signalFilterMembers(view.state).reduce((sum, s) => sum + (counts[s] ?? 0), 0) : undefined) : all}
        searchPlaceholder={t_i18n("Search signal, type or source")}
        filtersInPill
        // Each option with its icon (the Sources view's) and how many signals it keeps under the
        // other filters and the search, counted by the server on every signal (#2578, #3158).
        facetGrid
        facetCounts={facets ? { path: facets.trigger_path, source: facets.source } : undefined}
        exportRows={() => readEverySignal(pageQuery)}
        filters={[
          {
            key: "path",
            label: "Signal type",
            values: (s) => [s.trigger_path],
            options: paths.map((p) => ({
              value: p.id,
              label: t_i18n(p.label),
              icon: <Icon name={(PATH_ICON[p.id] ?? "activity") as IconName} size={16} className="text-default-secondary" />,
            })),
          },
          {
            key: "source",
            label: "Source",
            // Per provider (#4013): Censys finds a signal Shodan and Censys saw together.
            values: (s) => sourceKeys(s.source.provider),
            options: sources.map((p) => ({
              value: p,
              label: signalProviderName(p, t_i18n),
              icon: <SourceMark source={p} />,
            })),
          },
        ]}
        exportName="ctem-signals"
        urlKey={SIGNALS_TABLE_URL_KEY}
        storageKey={STORAGE_KEY}
        isLoading={isLoading && !data}
        isError={isError}
        onRetry={() => void refetch()}
        // The table's standard empty statement alone (Sam, 23 Nov 2026, #1344): the summary strip
        // above carries the connected count and the Sources page is one click away (header button).
        emptyLabel={anyConnected ? t_i18n("No signal seen yet: your sources are connected and nothing reached the loop.") : t_i18n("No signal yet: no source is connected.")}
        noResultsLabel={t_i18n("No signal matches these filters")}
        rowTestId="ctem-signal-row"
        selection={{
          selected,
          onChange: (keys) => {
            setAllMatching(false);
            setSelected(keys);
          },
          count: allMatching ? stateTotal : undefined,
          actions: selectionActions,
          disabledReason: (key) =>
            signals.find((s) => s.id === key)?.state === "case_opened" ? t_i18n("This signal opened a case: the case owns it now") : undefined,
        }}
      />
    </section>
  );
}
