// SPDX-License-Identifier: Apache-2.0

/**
 * The signals configuration page (#4640, distribution S1b of #4639), reached from the Signals header button
 * "Configuration": `/ctem/signals/configuration/<tab>` (its own route in App.tsx; `/ctem/signals/configuration`
 * and the former `/ctem/signals/sources` redirect to it), with "Back to Signals" first and three tabs.
 *
 * - Sources: one row per integration of a finding source, its intake switch (#4642: off, the integration is never
 *   read and its deliveries keep nothing), the kinds of finding it produces, its open findings of 30 days, its last
 *   sighting, the trigger paths it can feed and its state. Administrators switch the intake; a reader sees it.
 *   Last read (#5219): when the source's findings reader last ran, "Not read yet" when none did, or its error.
 * - Paths: the trigger paths by lens and the sources each one routes (the former signal sources page, #1519),
 *   with the case opening switch.
 * - Destinations: OpenCRQ, OpenCTI and OpenAEV, each off by default, its state read live (SignalsDestinationsTab, #4787).
 */
import { useState, type HTMLAttributes } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { BackButton } from "@/components/ui/back-button";
import { Button } from "@/components/ui/button";
import { CompactFigure } from "@/components/ui/compact-figure";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { useRowIsTarget } from "@/components/ui/row-target-context";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { DetailTabs, type DetailTab } from "@/components/ui/detail-tabs";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { OverflowMenu } from "@/components/ui/overflow-menu";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useChangeCtemSources,
  useCtemAddedSources,
  useCtemSignalPaths,
  useCtemSourceCatalog,
  type CtemAddedSource,
  type CtemSourceRef,
} from "@/hooks/api/useCtemSignalsApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { readTableState, storedPageSize, type DataTableDefaults } from "@/lib/data-table-state";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { CaseOpeningSwitch } from "../CaseOpeningSwitch";
import { AddSourceDialog } from "./AddSourceDialog";
import { itemsOfSource, PRODUCED_ITEM_LABEL, producedItemLabel } from "./produced-items";
import { ProducedIcons, SignalCount } from "./ProducedItems";
import { sourceReasonLine } from "./platform-sources";
import { SignalPathsTab } from "./SignalPathsTab";
import { SignalsDestinationsTab } from "./SignalsDestinationsTab";
import { SignalsOverviewTab } from "./SignalsOverviewTab";
import { SignalsRoutingMatrix } from "./SignalsRoutingMatrix";
import {
  CONFIGURATION_TABS,
  configurationHref,
  readConfigurationTab,
  signalSourceHref,
  type ConfigurationTab,
} from "./signals-configuration";
import {
  ADDED_SOURCE_STATE_LABEL,
  addedSourceKey,
  addedSourceName,
  addedSourceState,
  sourceRefOfKey,
  sourcesApiSort,
  type AddedSourceState,
} from "./signals-sources-model";
import { SIGNALS_PATH } from "./signals-route";

/** The tab labels. @i18n-keys */
const TAB_LABEL = { overview: "Overview", sources: "Sources", paths: "Paths", destinations: "Destinations" } as const satisfies Record<ConfigurationTab, string>;
const TAB_GLYPH = { overview: "layout-dashboard", sources: "satellite-dish", paths: "route", destinations: "send" } as const;

/** The views of the Sources tab: the table, or the routing matrix (#4686 slice 3c). @i18n-keys */
const SOURCES_VIEW_LABEL = { table: "Table", matrix: "Routing matrix" } as const;
type SourcesView = keyof typeof SOURCES_VIEW_LABEL;

function providerName(provider: string): string {
  return CTEM_PRODUCT_INFO[provider]?.name ?? INTEGRATION_PROVIDER_NAMES[provider] ?? provider;
}

export default function SignalsConfiguration() {
  const { t_i18n } = useFormatter();
  const { tab: segment } = useParams();
  const tab = readConfigurationTab(segment);
  // Each tab names its own route: the page sits under /ctem/signals, so the bar never derives it from the path.
  const tabs: DetailTab<ConfigurationTab>[] = CONFIGURATION_TABS.map((key) => ({
    key,
    label: TAB_LABEL[key],
    glyph: TAB_GLYPH[key],
    to: configurationHref(key),
    testId: `ctem-signals-configuration-tab-${key}`,
  }));
  return (
    <div className="space-y-4" data-testid="ctem-signals-configuration-page">
      <BackButton to={SIGNALS_PATH} label="Back to Signals" />
      <ListPageHeader
        title={t_i18n("Signals configuration")}
        info={t_i18n("Where the findings come from, which trigger paths route them to the exposure management loop, and which modules they are pushed to.")}
        infoLabel={t_i18n("About the signals configuration")}
        actions={tab === "paths" ? <CaseOpeningSwitch testId="ctem-signal-sources-case-opening" /> : undefined}
      />
      <DetailTabs tabs={tabs} active={tab} ariaLabel={t_i18n("Signals configuration")} testId="ctem-signals-configuration-tabs" />
      {tab === "overview" && <SignalsOverviewTab />}
      {tab === "sources" && <SourcesTab />}
      {tab === "paths" && (
        <div data-testid="ctem-signal-sources-page">
          <SignalPathsTab />
        </div>
      )}
      {tab === "destinations" && <SignalsDestinationsTab />}
    </div>
  );
}

/** A row's path count with the path names on hover: one tab stop of its own only when the row is not the target (#12070). */
function PathCount({ count }: { count: number }) {
  const { t_i18n } = useFormatter();
  const rowIsTarget = useRowIsTarget();
  return (
    <span tabIndex={rowIsTarget ? undefined : 0} className="whitespace-nowrap tabular-nums rounded-sm" data-testid="ctem-signals-source-paths">
      {t_i18n("{count, plural, =0 {No path} one {# path} other {# paths}}", { count })}
    </span>
  );
}

/** A row's failed read, its error on hover: one tab stop of its own only when the row is not the target (#12070). */
function ReadError(props: HTMLAttributes<HTMLSpanElement> & { "data-testid"?: string; "data-state"?: string }) {
  const { t_i18n } = useFormatter();
  const rowIsTarget = useRowIsTarget();
  return (
    <span
      data-testid="ctem-signals-source-read-error"
      {...props}
      tabIndex={rowIsTarget ? undefined : 0}
      className="flex items-center gap-1.5 whitespace-nowrap rounded-sm"
    >
      <Icon name="circle-alert" size={16} className="shrink-0 text-feedback-error-primary" aria-hidden />
      {t_i18n("Error")}
    </span>
  );
}

const SOURCES_URL_KEY = "src_";
const SOURCES_STORAGE_KEY = "ctem-signals-sources";
const SOURCES_PAGE_SIZE = 25;
const SOURCES_SORT = { key: "name", direction: "asc" } as const;

/**
 * The Sources tab (#4686): only the sources someone added, the single list of what feeds the signals. Being listed is
 * intake on; Pause keeps the routes; Remove takes the routes with it. Searched, filtered and paged on the server, so it
 * holds hundreds of rows. Columns are content-sized: a flexible name column capped with an ellipsis, numbers narrow
 * and right-aligned, the state at its longest label, the paths as a plain count with the names in a tooltip.
 */
function SourcesTab() {
  const { t_i18n, intl } = useFormatter();
  // Every CTEM right reads the sources (#5130); only an administrator adds, pauses, resumes or removes one.
  const { configure: isAdmin } = useCtemRights();
  const { toast } = useToast();
  const [searchParams] = useSearchParams();
  // The view is a display choice of this tab, not a route (path routes gate #10203): kept in the component.
  const [view, setView] = useState<SourcesView>("table");
  const [adding, setAdding] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [ConfirmEl, confirm] = useConfirm();
  const navigate = useNavigate();
  const change = useChangeCtemSources();
  const { count, exactCount } = useNumberFormat();
  const defaults: DataTableDefaults = { sort: SOURCES_SORT, pageSize: storedPageSize(SOURCES_STORAGE_KEY, SOURCES_PAGE_SIZE) };
  const table = readTableState(searchParams, SOURCES_URL_KEY, defaults);
  const sources = useCtemAddedSources(
    {
      q: table.search,
      // Every selected provider: the filter is multi-select, the API filters on the list (B7 on #4736).
      providers: table.filters.provider ?? [],
      states: table.filters.state ?? [],
      kinds: table.filters.kind ?? [],
      sort: sourcesApiSort(table.sort),
      offset: table.page * table.pageSize,
      limit: table.pageSize,
    },
  );
  const catalog = useCtemSourceCatalog();
  const { data: pathData } = useCtemSignalPaths();
  const pathLabel = new Map((pathData?.paths ?? []).map((p) => [p.id, t_i18n(p.label)]));
  const rows = sources.data?.sources ?? [];
  const pathNames = (r: CtemAddedSource) => r.paths.map((p) => pathLabel.get(p) ?? p).join(", ");
  const kindsText = (r: CtemAddedSource) => (r.kinds ?? []).map((k) => t_i18n(producedItemLabel(k))).join(", ");
  const nameOf = (r: CtemAddedSource) => addedSourceName(r, providerName);

  const run = (action: "pause" | "resume" | "remove", refs: CtemSourceRef[]) =>
    change.mutate(
      { action, sources: refs },
      {
        onSuccess: () => {
          setSelected([]);
          toast({
            title: t_i18n(SOURCE_ACTION_DONE[action], { count: refs.length }),
            variant: "success",
          });
        },
        onError: (err) => toast({ title: t_i18n("The sources were not changed"), description: err.message, variant: "error" }),
      },
    );
  const remove = async (refs: CtemSourceRef[], routed: number) => {
    const ok = await confirm({
      title: t_i18n("{count, plural, =0 {Remove no source?} one {Remove this source?} other {Remove # sources?}}", { count: refs.length }),
      description: t_i18n(
        "{paths, plural, =0 {It feeds no trigger path.} one {Its routes to # trigger path are removed with it.} other {Its routes to # trigger paths are removed with it.}} The signals already recorded stay.",
        { paths: routed },
      ),
      confirmLabel: t_i18n("Remove"),
    });
    if (ok) run("remove", refs);
  };

  const columns: DataTableColumn<CtemAddedSource>[] = [
    {
      key: "name",
      header: "Source",
      // The primary name column takes the free width: the table spans its card like every other table (Sam, 10 Dec 2026,
      // #4686 "Column widths"); the secondary columns step aside below 56rem (hideBelow), so 1080 never scrolls (B5 on #4736).
      fill: true,
      cell: (r) => (
        // The primary column takes the free width; a long name ends with an ellipsis (#4686 "Column widths").
        <span className="flex min-w-0 items-center gap-2">
          <ProviderLogo provider={r.provider} className="size-4 shrink-0" decorative />
          <span className="block min-w-0 flex-1">
            <TruncatedText text={nameOf(r)} className="block" />
            {r.integration_id && (
              <TruncatedText text={providerName(r.provider)} className="block content-compact text-default-secondary" />
            )}
          </span>
        </span>
      ),
      sortValue: (r) => nameOf(r).toLowerCase(),
      csv: (r) => nameOf(r),
    },
    {
      key: "kinds",
      header: "Produces",
      // #7468: the icons of its page's tiles, each named on hover, on one line: the column shrinks to its header, so
      // wrapped icons would stack on three lines. The free width goes to Source (B1, B4 on #4736; #5598).
      cell: (r) => (r.kinds?.length ? <ProducedIcons items={itemsOfSource(r)} className="flex-nowrap" /> : "-"),
      interactive: true,
      sortValue: (r) => kindsText(r),
      csv: (r) => kindsText(r),
      hideable: true,
      // Steps aside with Last finding below 56rem, so the table fits the 846 px card at 1080 in every language (B5 on #4736).
      hideBelow: "4xl",
    },
    {
      // #5598: the signals beside the findings, on the Overview's definition, so the two read together.
      key: "signals",
      header: "Signals (30 days)",
      hint: t_i18n("Events recorded on a trigger path in the last 30 days, as on the Overview. A finding can record several, or none if no path takes it. A signal several sources saw counts for each, so the rows can add up to more than the total."),
      align: "right",
      cell: (r) => <SignalCount value={r.signals_30d} />,
      sortValue: (r) => r.signals_30d ?? -1,
      csv: (r) => r.signals_30d ?? "",
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "last_signal",
      header: "Last signal",
      hint: t_i18n("When this source last recorded a signal. A dash: none in the last 30 days."),
      cell: (r) => <DateTimeCell value={r.last_signal_at ?? null} />,
      sortValue: (r) => r.last_signal_at ?? "",
      csv: (r) => r.last_signal_at ?? "",
      firstSort: "desc",
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "findings",
      header: "Findings (30 days)",
      hint: t_i18n("Open findings this source read in the last 30 days, each counted once however often it is read again."),
      align: "right",
      // The compact count with its exact value on hover (UX r1 B1 on #5220, design standards s.5).
      cell: (r) => (
        <CompactFigure className="tabular-nums" exact={exactCount(r.findings_30d ?? 0)}>
          {count(r.findings_30d ?? 0)}
        </CompactFigure>
      ),
      sortValue: (r) => r.findings_30d ?? 0,
      csv: (r) => r.findings_30d ?? 0,
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "last_seen",
      header: "Last finding",
      hint: t_i18n("When this source last read an open finding. A dash: none in the last 30 days."),
      cell: (r) => <DateTimeCell value={r.last_seen_at ?? null} />,
      sortValue: (r) => r.last_seen_at ?? "",
      csv: (r) => r.last_seen_at ?? "",
      firstSort: "desc",
      hideable: true,
      // Steps aside below 56rem (the 844 px card at 1080), still in the Columns pill and the CSV, as on main (#4670).
      hideBelow: "4xl",
    },
    {
      // #5219: when its findings reader last ran, never "0, no error" when none ran; the error on hover.
      key: "last_read",
      header: "Last read",
      hint: t_i18n("When the findings reader of this source last ran, found something or not. A dash: the source has no findings reader of its own."),
      cell: (r) => {
        if (!r.findings_reader) return <span className="text-default-secondary">-</span>;
        const run = r.last_run;
        if (!run) return <span className="whitespace-nowrap text-default-secondary">{t_i18n("Not read yet")}</span>;
        if (!run.error) return <DateTimeCell value={run.finished_at} />;
        return (
          <Tip content={t_i18n("Last read failed: {error}", { error: run.error })}>
            <ReadError />
          </Tip>
        );
      },
      csv: (r) => (r.last_run ? r.last_run.error || r.last_run.finished_at : ""),
      // Sorted by the API (UX r1 B3 on #5220): the reads by their end, then the failed ones, then the never read.
      sortValue: (r) => (r.findings_reader && r.last_run ? `${r.last_run.error ? 1 : 2}|${r.last_run.finished_at ?? ""}` : "0"),
      firstSort: "desc",
      hideable: true,
      interactive: true,
      // #5598 self-check: off by default since Signals and Last signal joined the table (fr at 1728 left Source ~75 px);
      // one click away in the Columns pill, always in the CSV.
      defaultHidden: true,
    },
    {
      key: "paths",
      header: "Paths",
      align: "right",
      sortValue: (r) => r.paths.length,
      firstSort: "desc",
      cell: (r) =>
        r.paths.length === 0 ? (
          <span className="whitespace-nowrap text-default-secondary">{t_i18n("None")}</span>
        ) : (
          <Tip content={pathNames(r)}>
            <PathCount count={r.paths.length} />
          </Tip>
        ),
      csv: (r) => pathNames(r),
      interactive: true,
    },
    {
      key: "state",
      header: "State",
      cell: (r) => {
        const state = addedSourceState(r);
        // #7523: a source whose signed calls are refused says since when and what to do.
        if (state === "error" && r.refused_calls) {
          const entry = { reason_code: isAdmin ? "calls_refused" : "calls_refused_ask", reason_params: { since: r.refused_calls.since } } as const;
          return (
            <Tip content={sourceReasonLine(entry, null, t_i18n, null, (iso) => formatShortDateTimeIntl(intl, iso))}>
              <ReadError data-testid="ctem-signals-source-state" data-state={state} />
            </Tip>
          );
        }
        // #7331: a source whose last read failed says why here, the Last read column being hidden by default.
        if (state === "error" && r.findings_reader && r.last_run?.error) {
          return (
            <Tip content={t_i18n("Last read failed: {error}", { error: r.last_run.error })}>
              <ReadError data-testid="ctem-signals-source-state" data-state={state} />
            </Tip>
          );
        }
        const icon = SOURCE_STATE_ICON[state];
        return (
          <span className="flex items-center gap-1.5 whitespace-nowrap" data-testid="ctem-signals-source-state" data-state={state}>
            <Icon name={icon.icon} size={16} className={cn("shrink-0", icon.className)} aria-hidden />
            {t_i18n(ADDED_SOURCE_STATE_LABEL[state])}
          </span>
        );
      },
      sortValue: (r) => addedSourceState(r),
      csv: (r) => addedSourceState(r),
      interactive: true,
    },
    {
      key: "created",
      header: "Added",
      cell: (r) => <DateTimeCell value={r.created_at} />,
      sortValue: (r) => r.created_at ?? "",
      csv: (r) => r.created_at ?? "",
      firstSort: "desc",
      hideable: true,
      // #5598 self-check: with Signals (30 days) beside Findings, Added steps aside below 56rem so Source keeps its
      // width at 1080 (fr read the Source header clipped, 72/69 px); still in the Columns pill and the CSV.
      hideBelow: "4xl",
    },
  ];
  const selectedRefs = selected.map(sourceRefOfKey);
  const selectedRows = rows.filter((r) => selected.includes(addedSourceKey(r)));
  const routedOf = (list: CtemAddedSource[]) => new Set(list.flatMap((r) => r.paths)).size;
  return (
    <div className="space-y-3" data-testid="ctem-signals-sources">
      {ConfirmEl}
      {isAdmin && <AddSourceDialog open={adding} onOpenChange={setAdding} />}
      <SegmentedFilter
        options={(Object.keys(SOURCES_VIEW_LABEL) as SourcesView[]).map((key) => ({ key, label: t_i18n(SOURCES_VIEW_LABEL[key]) }))}
        value={view}
        onChange={setView}
        selection="radio"
        ariaLabel={t_i18n("Sources view")}
        testId="ctem-signals-sources-view"
      />
      {view === "matrix" ? (
        <SignalsRoutingMatrix readOnly={!isAdmin} />
      ) : (
      <DataTable
        rows={rows}
        columns={columns}
        rowKey={addedSourceKey}
        server={{ total: sources.data?.total ?? 0 }}
        // Full width, the Source column takes the free width (#4686 "Column widths" as corrected 10 Dec 2026 22:14Z).
        // A row opens the source's page (#4686 slice 3b).
        onRowClick={(r) => navigate(signalSourceHref(addedSourceKey(r)))}
        searchPlaceholder={t_i18n("Search sources")}
        filters={[
          {
            key: "provider",
            label: "Provider",
            options: (catalog.data?.providers ?? []).map((p) => ({ value: p.provider, label: providerName(p.provider) })),
          },
          {
            key: "kind",
            label: "Produces",
            options: Object.entries(PRODUCED_ITEM_LABEL).map(([value, label]) => ({ value, label: t_i18n(label) })),
          },
          {
            key: "state",
            label: "State",
            // The four states the State column shows, filtered by the API on the same computed state (B3 on #4736).
            options: (Object.keys(ADDED_SOURCE_STATE_LABEL) as AddedSourceState[]).map((value) => ({
              value,
              label: t_i18n(ADDED_SOURCE_STATE_LABEL[value]),
            })),
          },
        ]}
        toolbar={
          isAdmin ? (
            <Button className="gap-1.5" onClick={() => setAdding(true)} data-testid="ctem-signals-add-source">
              <Icon name="plus" size={16} aria-hidden />
              {t_i18n("Add source")}
            </Button>
          ) : undefined
        }
        selection={
          isAdmin
            ? {
                selected,
                onChange: setSelected,
                actions: (
                  <span className="flex gap-2">
                    <Button variant="secondary" size="sm" onClick={() => run("pause", selectedRefs)}>
                      {t_i18n("Pause")}
                    </Button>
                    <Button variant="secondary" size="sm" onClick={() => run("resume", selectedRefs)}>
                      {t_i18n("Resume")}
                    </Button>
                    <Button variant="secondary" size="sm" onClick={() => void remove(selectedRefs, routedOf(selectedRows))}>
                      {t_i18n("Remove")}
                    </Button>
                  </span>
                ),
              }
            : undefined
        }
        rowActions={
          isAdmin
            ? (r) => (
                <OverflowMenu
                  label={t_i18n("Actions for {name}", { name: r.name })}
                  items={[
                    r.paused
                      ? { id: "resume", label: t_i18n("Resume"), glyph: "circle-play", onSelect: () => run("resume", [r]) }
                      : { id: "pause", label: t_i18n("Pause"), glyph: "circle-stop", onSelect: () => run("pause", [r]) },
                    { id: "remove", label: t_i18n("Remove"), glyph: "trash-2", destructive: true, separatorBefore: true, onSelect: () => void remove([r], r.paths.length) },
                  ]}
                />
              )
            : undefined
        }
        defaultSort={SOURCES_SORT}
        defaultPageSize={SOURCES_PAGE_SIZE}
        storageKey={SOURCES_STORAGE_KEY}
        exportName="ctem-signals-sources"
        urlKey={SOURCES_URL_KEY}
        isLoading={sources.isLoading}
        isError={sources.isError}
        onRetry={() => sources.refetch()}
        emptyLabel={t_i18n("No signal source added")}
        emptyContent={
          <div className="space-y-2 content-base text-default-secondary" data-testid="ctem-signals-sources-empty">
            <p>
              {isAdmin
                ? t_i18n("No signal source added. Add the integrations you want signals from, then route them to trigger paths.")
                : t_i18n("No signal source added yet.")}
            </p>
            {isAdmin && (
              <Button className="gap-1.5" onClick={() => setAdding(true)}>
                <Icon name="plus" size={16} aria-hidden />
                {t_i18n("Add source")}
              </Button>
            )}
          </div>
        }
        rowTestId="ctem-signals-source-row"
      />
      )}
    </div>
  );
}

/** The toast of a bulk action. @i18n-keys */
const SOURCE_ACTION_DONE = {
  pause: "{count, plural, =0 {No source paused} one {Source paused} other {# sources paused}}",
  resume: "{count, plural, =0 {No source resumed} one {Source resumed} other {# sources resumed}}",
  remove: "{count, plural, =0 {No source removed} one {Source removed} other {# sources removed}}",
} as const;

const SOURCE_STATE_ICON: Record<AddedSourceState, { icon: "circle-check" | "circle-stop" | "circle-alert" | "circle-plus" | "building-2"; className: string }> = {
  reading: { icon: "circle-check", className: "text-feedback-success-primary" },
  paused: { icon: "circle-stop", className: "text-default-secondary" },
  error: { icon: "circle-alert", className: "text-feedback-error-primary" },
  not_connected: { icon: "circle-plus", className: "text-default-secondary" },
  pass_not_set_up: { icon: "circle-alert", className: "text-feedback-warning-primary" },
  no_organization: { icon: "building-2", className: "text-default-secondary" },
  unrouted: { icon: "circle-alert", className: "text-feedback-warning-primary" },
};


