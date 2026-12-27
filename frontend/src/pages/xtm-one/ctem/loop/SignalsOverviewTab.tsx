// SPDX-License-Identifier: Apache-2.0

/**
 * The Overview tab of the signals configuration, its first tab: a small dashboard (#4786, Sam, 11 Dec 2026, replacing
 * the flow of #4686 slice 3c). Top to bottom, full width: a banner only when something needs an administrator's action,
 * five number tiles (sources, trigger paths fed, signals and findings of 30 days, destinations on), the signals per
 * day by lens over 30 days, then the five busiest sources and trigger paths. Plain counts, never N/N. With no source
 * added yet it is the first-run state: one action, "Add your first source". #5598: signals and findings side by side,
 * each defined on screen (a signal is an event a trigger path recorded, a finding an item a source read, counted once):
 * the chart shows the findings first seen per day by kind on its Findings view, Top sources ranks either, and the
 * findings figures are the Sources table's, so the tile, Top sources and the table add up.
 */
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Alert, Icon, type IconName } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { PINNED_AXIS_WIDTH } from "@/components/ui/charts/chart-scroller";
import { CHART_TOOLTIP_PROPS } from "@/components/ui/charts/chart-tooltip";
import { RankedBars } from "@/components/ui/charts/ranked-bars";
import { Skeleton } from "@/components/ui/skeleton";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useCtemSignalCounts,
  useCtemSignalPaths,
  useEveryCtemAddedSource,
  useExposureDestinations,
  useExposureFindingsByDay,
  type CtemAddedSource,
} from "@/hooks/api/useCtemSignalsApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { EVALUATION_CHART_COLORS } from "@/lib/constants";
import { exactCount, formatCount } from "@/lib/number-format";
import { formatTimeAgo } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { Tile } from "../NumberTilesCard";
import { AddSourceDialog } from "./AddSourceDialog";
import { configurationHref, signalPathHref, signalSourceHref } from "./signals-configuration";
import {
  OVERVIEW_FINDING_KINDS,
  OVERVIEW_LENSES,
  dayTotals,
  findingDayTotals,
  findingsByDay,
  findingsBySource,
  findingsKept,
  needsAction,
  nothingNeedsAction,
  pathsFed,
  signalsByDay,
  signalsBySource,
  sourceStateCounts,
  topEntries,
  utcDayStart,
  type FindingDayRow,
  type TopEntry,
} from "./signals-overview-model";
import { SIGNALS_TABLE_URL_KEY, signalsHref } from "./signals-route";
import { FINDING_KIND_LABEL, providerDisplayName } from "./signals-sources-model";

/** The window of the dashboard, in days. */
const WINDOW_DAYS = 30;
/** The rows each top list keeps. */
const TOP = 5;
const TICK = { fill: "var(--text-default-secondary)", fontSize: 11 };

/** The lens names. @i18n-keys */
const LENS_LABEL = { inside: "Inside", outside: "Outside", world: "World" } as const;
/** One fill per lens: the first three colours of the contrast-checked chart palette. */
const LENS_FILL = { inside: EVALUATION_CHART_COLORS[0], outside: EVALUATION_CHART_COLORS[1], world: EVALUATION_CHART_COLORS[2] } as const;
/** One fill per kind of finding, from the same palette (#5598). */
const KIND_FILL = {
  vulnerability: EVALUATION_CHART_COLORS[0],
  code_flaw: EVALUATION_CHART_COLORS[1],
  secret: EVALUATION_CHART_COLORS[2],
  misconfiguration: EVALUATION_CHART_COLORS[3],
  exposure: EVALUATION_CHART_COLORS[4],
} as const;

/** What the chart and Top sources count (#5598). @i18n-keys */
const MEASURE_LABEL = { signals: "Signals", findings: "Findings" } as const;
type Measure = keyof typeof MEASURE_LABEL;

function ActionRow({ icon, tone, text, to, testId }: { icon: IconName; tone: string; text: string; to: string; testId: string }) {
  const { t_i18n } = useFormatter();
  return (
    <span role="listitem" className="flex items-center justify-between gap-3 py-1" data-testid={testId}>
      <span className="flex min-w-0 items-center gap-2">
        <Icon name={icon} size={16} className={cn("shrink-0", tone)} aria-hidden />
        <span className="min-w-0">{text}</span>
      </span>
      <Link to={to} className="shrink-0 rounded-sm text-accent hover:underline">
        {t_i18n("Review")}
      </Link>
    </span>
  );
}

function MeasureSwitch({ value, onChange, testId }: { value: Measure; onChange: (m: Measure) => void; testId: string }) {
  const { t_i18n } = useFormatter();
  return (
    <SegmentedFilter
      options={(Object.keys(MEASURE_LABEL) as Measure[]).map((key) => ({ key, label: t_i18n(MEASURE_LABEL[key]) }))}
      value={value}
      onChange={onChange}
      selection="radio"
      size="sm"
      ariaLabel={t_i18n("Signals or findings")}
      testId={testId}
    />
  );
}

function TopList({
  title,
  entries,
  total,
  viewAll,
  empty,
  testId,
  measure,
}: {
  title: string;
  entries: TopEntry[];
  total: number;
  viewAll: string;
  empty: string;
  testId: string;
  measure?: { value: Measure; onChange: (m: Measure) => void };
}) {
  const { t_i18n, intl } = useFormatter();
  return (
    // Side by side, the sibling cards share their header row (subgrid): a title that wraps in one language keeps the
    // rows of both lists on one line (#5598 self-check, es and ja at 1080).
    <Card className="min-w-0 lg:row-span-2 lg:grid lg:grid-rows-subgrid lg:gap-y-0" data-testid={testId}>
      <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
        <CardTitle className="min-w-0">{title}</CardTitle>
        {/* The switch sits with View all on the right, and every TopList header keeps the switch's height, so the rows of sibling cards line up (#5598 UX B2). */}
        <div className="flex min-h-7 shrink-0 items-center gap-3" data-testid={`${testId}-actions`}>
          {measure && <MeasureSwitch value={measure.value} onChange={measure.onChange} testId={`${testId}-measure`} />}
          <Link to={viewAll} className="shrink-0 rounded-sm content-compact text-accent hover:underline" data-testid={`${testId}-view-all`}>
            {t_i18n("View all")}
          </Link>
        </div>
      </CardHeader>
      {/* A grid item of the card: without min-w-0 a long path name (fr, es at 1080) pushed the bars out of it. */}
      <CardContent className="min-w-0">
        <RankedBars
          items={entries.map((e) => ({ key: e.key, label: e.label, title: e.label, value: e.count, href: e.href }))}
          format={(v) => formatCount(intl.locale, v)}
          exact={(v) => exactCount(intl.locale, v)}
          total={total}
          emptyLabel={empty}
        />
      </CardContent>
    </Card>
  );
}

/** The findings first seen per day, stacked by kind (#5598): the same axes and stacking as the signals chart. */
function FindingsChart({ loading, days, total }: { loading: boolean; days: FindingDayRow[]; total: number }) {
  const { t_i18n, intl } = useFormatter();
  const n = (v: number) => formatCount(intl.locale, v);
  if (loading) return <Skeleton className="h-[260px] w-full" />;
  if (total === 0) {
    return <p className="flex h-[120px] items-center justify-center content-base text-default-secondary">{t_i18n("No new finding in the last 30 days.")}</p>;
  }
  const shown = OVERVIEW_FINDING_KINDS.filter((kind) => days.some((d) => d[kind] > 0));
  return (
    <div className="space-y-2" data-testid="ctem-signals-overview-findings-chart">
      <div className="h-[260px] w-full">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={days} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
            <CartesianGrid vertical={false} strokeDasharray="3 3" stroke="var(--border-elevation-subtle)" opacity={0.4} />
            <XAxis
              dataKey="date"
              tickFormatter={(v) => intl.formatDate(`${String(v)}T00:00:00Z`, { day: "numeric", month: "short", timeZone: "UTC" })}
              tick={TICK}
              stroke="var(--border-elevation-subtle)"
              minTickGap={12}
            />
            <YAxis allowDecimals={false} tickFormatter={(v) => n(Number(v))} tick={TICK} stroke="var(--border-elevation-subtle)" width={PINNED_AXIS_WIDTH} />
            <Tooltip
              {...CHART_TOOLTIP_PROPS}
              labelFormatter={(v) => intl.formatDate(`${String(v)}T00:00:00Z`, { day: "numeric", month: "long", timeZone: "UTC" })}
              formatter={(value, key) => [exactCount(intl.locale, Number(value)), t_i18n(FINDING_KIND_LABEL[key as keyof typeof FINDING_KIND_LABEL] ?? String(key))]}
              cursor={{ fill: "color-mix(in srgb, var(--text-default-primary) calc(0.06 * 100%), transparent)" }}
            />
            {shown.map((kind) => (
              <Bar key={kind} dataKey={kind} stackId="kind" fill={KIND_FILL[kind]} isAnimationActive={false} />
            ))}
          </BarChart>
        </ResponsiveContainer>
      </div>
      <ul className="flex flex-wrap gap-x-4 gap-y-1 content-caption text-default-secondary" data-testid="ctem-signals-overview-findings-chart-legend">
        {shown.map((kind) => (
          <li key={kind} className="flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full" style={{ background: KIND_FILL[kind] }} aria-hidden />
            {t_i18n(FINDING_KIND_LABEL[kind])}
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * The top source row a provider opens: its one source's page; with no source added for it (signals read through the
 * platform, #4786 retest C5), the signals list filtered on that source over the same window; with several, the Sources
 * tab filtered on the provider.
 */
function sourceTarget(provider: string, added: readonly CtemAddedSource[], recordedSince: string): string {
  const mine = added.filter((s) => s.provider === provider);
  if (mine.length === 1) return signalSourceHref(`${mine[0].provider}:${mine[0].integration_id}`);
  if (mine.length === 0) return `${signalsHref({ recordedSince })}&${SIGNALS_TABLE_URL_KEY}f_source=${encodeURIComponent(provider)}`;
  return configurationHref("sources", `?src_f_provider=${encodeURIComponent(provider)}`);
}

export function SignalsOverviewTab() {
  const { t_i18n, intl } = useFormatter();
  // Every CTEM right reads the overview (#5130); only an administrator adds a source.
  const { configure: isAdmin } = useCtemRights();
  const [adding, setAdding] = useState(false);
  const [chartMeasure, setChartMeasure] = useState<Measure>("signals");
  const [topMeasure, setTopMeasure] = useState<Measure>("signals");
  const now = useNow();
  // From the start of a UTC day, so the query key holds for the day; two windows, for the delta.
  const since = new Date(utcDayStart(now, 2 * WINDOW_DAYS - 1)).toISOString();
  const windowStart = new Date(utcDayStart(now, WINDOW_DAYS - 1)).toISOString();
  const paths = useCtemSignalPaths();
  const sources = useEveryCtemAddedSource();
  const destinations = useExposureDestinations();
  const byDay = useCtemSignalCounts(["recorded_day", "lens"], since);
  const bySource = useCtemSignalCounts(["source"], windowStart);
  const findingDays = useExposureFindingsByDay(since);
  const n = (v: number) => formatCount(intl.locale, v);
  const whole = (v: number) => exactCount(intl.locale, v);

  const day = useMemo(() => signalsByDay(byDay.data?.rows ?? [], now, WINDOW_DAYS), [byDay.data, now]);
  const findingDay = useMemo(() => findingsByDay(findingDays.data?.rows ?? [], now, WINDOW_DAYS), [findingDays.data, now]);

  if (paths.isLoading || sources.isLoading) {
    return <Skeleton className="h-48 w-full" data-testid="ctem-signals-overview-loading" />;
  }
  const added = sources.data ?? [];
  if (added.length === 0) {
    return (
      <Card data-testid="ctem-signals-overview-first-run">
        {isAdmin && <AddSourceDialog open={adding} onOpenChange={setAdding} />}
        <CardContent className="space-y-3 pt-6 content-base">
          <p className="text-default-secondary">
            {isAdmin
              ? t_i18n("No signal source added. Add the integrations you want signals from, then route them to trigger paths.")
              : t_i18n("No signal source added yet.")}
          </p>
          {isAdmin && (
            <Button className="gap-1.5" onClick={() => setAdding(true)} data-testid="ctem-signals-overview-add-source">
              <Icon name="plus" size={16} aria-hidden />
              {t_i18n("Add your first source")}
            </Button>
          )}
        </CardContent>
      </Card>
    );
  }

  const pathList = paths.data?.paths ?? [];
  const states = sourceStateCounts(added);
  const fed = pathsFed(pathList);
  const destinationList = destinations.data?.destinations ?? [];
  const on = destinationList.filter((d) => d.enabled);
  const failing = on.filter((d) => d.state === "error").length;
  const lastPush = on
    .map((d) => d.last_success_at)
    .filter((v): v is string => !!v && !Number.isNaN(Date.parse(v)))
    .sort()
    .pop();
  const actions = needsAction(pathList, states.error, failing);
  const spark = dayTotals(day.days);

  const kept = findingsKept(added);
  const providerCounts = topMeasure === "signals" ? signalsBySource(bySource.data?.rows ?? []) : findingsBySource(added);
  const topSources = topEntries(
    [...providerCounts].map(([provider, count]) => ({ key: provider, label: providerDisplayName(provider), count, href: sourceTarget(provider, added, windowStart) })),
    TOP,
  );
  const topPaths = topEntries(
    pathList.map((p) => ({ key: p.id, label: t_i18n(p.label), count: p.count_30d ?? 0, href: signalPathHref(p.id) })),
    TOP,
  );
  const pathsTotal = pathList.reduce((sum, p) => sum + (p.count_30d ?? 0), 0);
  const firstSeenText = (write: (v: number) => string) =>
    t_i18n("{count, plural, =0 {open now, none first seen} other {open now, {first} first seen, {closed} of them closed}}", {
      count: findingDay.current,
      first: write(findingDay.current),
      closed: write(findingDay.closed),
    });
  const chartTotalText = (write: (v: number) => string) =>
    chartMeasure === "signals"
      ? t_i18n("{count, plural, =0 {No signal recorded} one {{shown} signal recorded} other {{shown} signals recorded}}", { count: day.current, shown: write(day.current) })
      : t_i18n("{count, plural, =0 {No new finding} one {{shown} new finding} other {{shown} new findings}}", { count: findingDay.current, shown: write(findingDay.current) });

  return (
    <div className="space-y-4" data-testid="ctem-signals-overview">
      {/* The fixes are an administrator's (#5130 UX r1 B1): a viewer reads the same states on the tiles below. */}
      {isAdmin && !nothingNeedsAction(actions) && (
        // The DS Alert (UX round 1 B1): one row per cause, each with its own Review link, so the trailing action slot
        // is not used (same layout as NewBuiltinToolsNotice).
        <Alert
          severity="warning"
          data-testid="ctem-signals-overview-needs-action"
          title={t_i18n("Needs action")}
          description={
          <span role="list" className="block">
            {actions.sourcesInError > 0 && (
              <ActionRow
                icon="circle-alert"
                tone="text-feedback-warning-tertiary"
                text={t_i18n("{count, plural, one {# source in error} other {# sources in error}}", { count: actions.sourcesInError })}
                to={configurationHref("sources", "?src_f_state=error")}
                testId="ctem-signals-overview-sources-error"
              />
            )}
            {actions.webhooksWaiting > 0 && (
              <ActionRow
                icon="clock"
                tone="text-feedback-warning-tertiary"
                text={t_i18n("{count, plural, one {# webhook waits for its secret} other {# webhooks wait for their secret}}", { count: actions.webhooksWaiting })}
                to={configurationHref("paths")}
                testId="ctem-signals-overview-webhooks-waiting"
              />
            )}
            {actions.pathsWithoutSource.length > 0 && (
              <ActionRow
                icon="route"
                tone="text-feedback-warning-tertiary"
                text={t_i18n("{count, plural, one {# trigger path has no source} other {# trigger paths have no source}}", { count: actions.pathsWithoutSource.length })}
                to={configurationHref("paths")}
                testId="ctem-signals-overview-paths-unfed"
              />
            )}
            {actions.destinationsFailing > 0 && (
              <ActionRow
                icon="send"
                tone="text-feedback-warning-tertiary"
                text={t_i18n("{count, plural, one {# destination failing} other {# destinations failing}}", { count: actions.destinationsFailing })}
                to={configurationHref("destinations")}
                testId="ctem-signals-overview-destinations-failing"
              />
            )}
          </span>
          }
        />
      )}

      <Card data-testid="ctem-signals-overview-tiles">
        <CardContent className="grid auto-rows-fr grid-cols-1 gap-3 p-4 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-5">
          <Tile
            id="overview-sources"
            title={t_i18n("Sources")}
            value={n(added.length)}
            context={t_i18n("{reading} reading, {waiting} waiting, {error} in error, {paused} paused", {
              reading: n(states.reading),
              waiting: n(states.waiting),
              error: n(states.error),
              paused: n(states.paused),
            })}
            href={configurationHref("sources")}
          />
          <Tile
            id="overview-paths"
            title={t_i18n("Trigger paths fed")}
            value={n(fed.fed)}
            context={t_i18n("{count, plural, =0 {every path has a source} one {# with no source} other {# with no source}}", { count: fed.unfed })}
            href={configurationHref("paths")}
          />
          <Tile
            id="overview-signals"
            title={t_i18n("Signals, 30 days")}
            value={n(day.current)}
            exact={whole(day.current)}
            context={t_i18n("events your trigger paths recorded")}
            hint={t_i18n("A signal is an event a trigger path recorded from a source. A finding seen again can record a new signal, so signals and findings do not add up. The delta compares with the 30 days before.")}
            delta={day.current - day.previous}
            spark={spark}
            href={signalsHref({ recordedSince: windowStart })}
          />
          <Tile
            id="overview-findings"
            title={t_i18n("Findings, 30 days")}
            value={n(kept)}
            exact={whole(kept)}
            // One tile, one measure (#5698): the value is the open findings, the first seen of the window include findings
            // closed since, so they are a context line that names its closed ones, never a delta of the value.
            context={firstSeenText(n)}
            contextExact={firstSeenText(whole)}
            // The closed count ends the line: it wraps to a second line rather than being cut in fr, es or ja (#5698 UX B1).
            contextWraps
            hint={t_i18n("A finding is an item a source read, a vulnerability or a leaked secret, counted once however often it is read again. The value counts the open findings seen in 30 days, as the Sources table. The bars count the findings first seen each day, open or closed since, and the line below the value says how many of them are closed.")}
            spark={findingDayTotals(findingDay.days)}
            href={configurationHref("sources", "?src_sort=findings%3Adesc")}
          />
          <Tile
            id="overview-destinations"
            title={t_i18n("Destinations on")}
            value={n(on.length)}
            context={
              on.length === 0
                ? t_i18n("none on")
                : lastPush
                  ? t_i18n("last push {when}", { when: formatTimeAgo(intl, lastPush, now) })
                  : t_i18n("nothing pushed yet")
            }
            href={configurationHref("destinations")}
          />
        </CardContent>
      </Card>

      <Card className="w-full" data-testid="ctem-signals-overview-chart-card">
        <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
          <span className="min-w-0 space-y-1.5">
            <CardTitle>{chartMeasure === "signals" ? t_i18n("Signals per day by lens") : t_i18n("New findings per day by kind")}</CardTitle>
            <p className="content-base text-default-secondary">
              {/* Bottom-aligned: an inline box that hides its overflow otherwise sits above the line it is in. */}
              <TruncatedText text={chartTotalText(n)} full={chartTotalText(whole)} className="inline-block max-w-full align-bottom" />
              {" · "}
              {chartMeasure === "signals"
                ? t_i18n("The signals recorded each day of the last 30 days (UTC), stacked by lens.")
                : t_i18n("The findings your sources read for the first time each day of the last 30 days (UTC), stacked by kind.")}
            </p>
          </span>
          {/* shrink-0: beside a two-line subtitle at 1080 the switch must keep one row (#5598 self-check). */}
          <div className="shrink-0">
            <MeasureSwitch value={chartMeasure} onChange={setChartMeasure} testId="ctem-signals-overview-chart-measure" />
          </div>
        </CardHeader>
        <CardContent>
        {chartMeasure === "findings" ? (
          <FindingsChart loading={findingDays.isLoading} days={findingDay.days} total={findingDay.current} />
        ) : byDay.isLoading ? (
          <Skeleton className="h-[260px] w-full" />
        ) : day.current === 0 ? (
          <p className="flex h-[120px] items-center justify-center content-base text-default-secondary">{t_i18n("No signal in the last 30 days.")}</p>
        ) : (
          <div className="space-y-2" data-testid="ctem-signals-overview-chart">
            <div className="h-[260px] w-full">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={day.days} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                  <CartesianGrid vertical={false} strokeDasharray="3 3" stroke="var(--border-elevation-subtle)" opacity={0.4} />
                  <XAxis
                    dataKey="date"
                    tickFormatter={(v) => intl.formatDate(`${String(v)}T00:00:00Z`, { day: "numeric", month: "short", timeZone: "UTC" })}
                    tick={TICK}
                    stroke="var(--border-elevation-subtle)"
                    minTickGap={12}
                  />
                  <YAxis allowDecimals={false} tickFormatter={(v) => n(Number(v))} tick={TICK} stroke="var(--border-elevation-subtle)" width={PINNED_AXIS_WIDTH} />
                  <Tooltip
                    {...CHART_TOOLTIP_PROPS}
                    labelFormatter={(v) => intl.formatDate(`${String(v)}T00:00:00Z`, { day: "numeric", month: "long", timeZone: "UTC" })}
                    formatter={(value, key) => [exactCount(intl.locale, Number(value)), t_i18n(LENS_LABEL[key as keyof typeof LENS_LABEL] ?? String(key))]}
                    cursor={{ fill: "color-mix(in srgb, var(--text-default-primary) calc(0.06 * 100%), transparent)" }}
                  />
                  {OVERVIEW_LENSES.map((lens) => (
                    <Bar key={lens} dataKey={lens} stackId="lens" fill={LENS_FILL[lens]} isAnimationActive={false} />
                  ))}
                </BarChart>
              </ResponsiveContainer>
            </div>
            <ul className="flex flex-wrap gap-x-4 gap-y-1 content-caption text-default-secondary" data-testid="ctem-signals-overview-chart-legend">
              {OVERVIEW_LENSES.map((lens) => (
                <li key={lens} className="flex items-center gap-1.5">
                  <span className="h-2 w-2 rounded-full" style={{ background: LENS_FILL[lens] }} aria-hidden />
                  {t_i18n(LENS_LABEL[lens])}
                </li>
              ))}
            </ul>
          </div>
        )}
        </CardContent>
      </Card>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <TopList
          title={t_i18n("Top sources, 30 days")}
          entries={topSources}
          // The share is of the distinct signals: one that two providers saw is on both rows, once in the total (#6855).
          total={topMeasure === "signals" ? (bySource.data?.total ?? 0) : [...providerCounts.values()].reduce((a, b) => a + b, 0)}
          viewAll={configurationHref("sources", topMeasure === "signals" ? "?src_sort=signals%3Adesc" : "?src_sort=findings%3Adesc")}
          empty={topMeasure === "signals" ? t_i18n("No source recorded a signal in 30 days") : t_i18n("No source read an open finding in 30 days")}
          testId="ctem-signals-overview-top-sources"
          measure={{ value: topMeasure, onChange: setTopMeasure }}
        />
        <TopList
          title={t_i18n("Top trigger paths, 30 days")}
          entries={topPaths}
          total={pathsTotal}
          viewAll={configurationHref("paths")}
          empty={t_i18n("No trigger path recorded a signal in 30 days")}
          testId="ctem-signals-overview-top-paths"
        />
      </div>
    </div>
  );
}
