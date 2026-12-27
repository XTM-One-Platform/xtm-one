/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

import { useMemo, type ComponentProps } from "react";
import { useSearchParams } from "react-router-dom";
import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Icon, type IconName } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { DiffBadge } from "@/components/ui/diff-badge";
import { EmptyState } from "@/components/ui/empty-state";
import { MaskedCost } from "@/components/ui/masked-cost";
import { RankedBars } from "@/components/ui/charts/ranked-bars";
import { CHART_TOOLTIP_PROPS } from "@/components/ui/charts/chart-tooltip";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { Skeleton } from "@/components/ui/skeleton";
import { StatCard } from "@/components/ui/stat-card";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useCostDataAvailability } from "@/hooks/useCostDataAvailability";
import { useAgentAdoption } from "@/hooks/api/useAgentApi";
import { useTraceAnalyticsSummary } from "@/hooks/api/useTraceApi";
import { useFormatter } from "@/i18n";
import { CHANNEL_TYPE_LABELS, EVALUATION_CHART_COLORS, REFETCH_INTERVAL_SLOW } from "@/lib/constants";
import { exactCompactCost, exactMetricValue, formatCompactCost, formatCompactNumber, formatShortDate } from "@/lib/utils";
import { PERIOD_LABELS, PREVIOUS_PERIOD_LABELS } from "@/pages/analytics/constants";
import type { Agent, AgentAdoption, AgentAdoptionPeriod, AgentAdoptionUser } from "@/types";

/** The windows the view offers, as the LLM Analytics labels them. */
const ADOPTION_PERIODS: readonly AgentAdoptionPeriod[] = ["7d", "30d", "90d", "180d", "1y"];
const DEFAULT_PERIOD: AgentAdoptionPeriod = "30d";
/** The view's window in the URL, beside the Performance view's table keys. */
const PERIOD_URL_KEY = "ad_period";

/** A StatCard glyph rendered by the library <Icon name>, as HealthOverviewTab does. */
const glyph = (name: IconName) =>
  (({ className }: { className?: string }) => <Icon name={name} size={16} className={className} aria-hidden />) as unknown as ComponentProps<
    typeof StatCard
  >["icon"];
const WARNING_GLYPH = glyph("triangle-alert");
const USERS_GLYPH = glyph("users");
// The library has no percent, user-minus nor coin glyph: a column chart for the rate, a crossed eye
// for who does not use it, a price tag for the cost (as EvaluationCostCards).
const RATE_GLYPH = glyph("chart-column");
const NEW_USERS_GLYPH = glyph("user-plus");
const NOT_USING_GLYPH = glyph("eye-off");
const MESSAGES_GLYPH = glyph("message-square");
const FEEDBACK_GLYPH = glyph("thumbs-up");
const COST_GLYPH = glyph("tag");
const EXECUTIONS_GLYPH = glyph("zap");
/** How many users the top and least-active cards rank. */
const RANKED_CARD_SIZE = 5;

const TICK = { fill: "var(--text-default-secondary)", fontSize: 11 };

function readPeriod(value: string | null): AgentAdoptionPeriod {
  return (ADOPTION_PERIODS as readonly string[]).includes(value ?? "") ? (value as AgentAdoptionPeriod) : DEFAULT_PERIOD;
}

function formatShare(value: number | null): string {
  if (value === null || Number.isNaN(value)) return "—";
  return `${Math.round(value * 100)}%`;
}

function formatAverage(value: number | null): string {
  if (value === null || Number.isNaN(value)) return "—";
  return value < 10 ? value.toFixed(1) : formatCompactNumber(Math.round(value));
}

function avgCostPerRequest(totalCost: number | undefined, requests: number | undefined): number | null {
  if (totalCost === undefined || requests === undefined || requests <= 0) return null;
  return totalCost / requests;
}

/** Every active user of the window: client-side search and sort over the API's list. */
function useUserColumns() {
  return useMemo<DataTableColumn<AgentAdoptionUser>[]>(
    () => [
      {
        key: "name",
        header: "User",
        cell: (row) => (
          <TruncatedText text={row.name} tip={row.email ?? undefined} className="block max-w-[260px]" />
        ),
        sortValue: (row) => row.name.toLowerCase(),
      },
      {
        key: "messages",
        header: "Messages",
        cell: (row) => <span className="tabular-nums">{formatCompactNumber(row.messages)}</span>,
        sortValue: (row) => row.messages,
        align: "right",
        firstSort: "desc",
      },
      {
        key: "conversations",
        hideable: true,
        header: "Conversations",
        cell: (row) => <span className="tabular-nums">{formatCompactNumber(row.conversations)}</span>,
        sortValue: (row) => row.conversations,
        align: "right",
        firstSort: "desc",
      },
      {
        key: "positive",
        hideable: true,
        header: "Positive",
        cell: (row) => <span className="tabular-nums">{row.feedback_positive}</span>,
        sortValue: (row) => row.feedback_positive,
        align: "right",
        firstSort: "desc",
      },
      {
        key: "negative",
        hideable: true,
        header: "Negative",
        cell: (row) => <span className="tabular-nums">{row.feedback_negative}</span>,
        sortValue: (row) => row.feedback_negative,
        align: "right",
        firstSort: "desc",
      },
      {
        key: "last_active_at",
        hideable: true,
        header: "Last active",
        cell: (row) => <DateTimeCell value={row.last_active_at} />,
        sortValue: (row) => row.last_active_at,
        firstSort: "desc",
      },
      {
        key: "first_seen_at",
        hideable: true,
        header: "First used",
        cell: (row) => <DateTimeCell value={row.first_seen_at} />,
        sortValue: (row) => row.first_seen_at,
      },
    ],
    [],
  );
}

function DailyActivityChart({ daily }: { daily: AgentAdoption["daily"] }) {
  const { t_i18n } = useFormatter();
  const usersLabel = t_i18n("Active users");
  const messagesLabel = t_i18n("Messages");
  const hasActivity = daily.some((point) => point.messages > 0);
  return (
    <Card>
      <CardContent className="p-4">
        {!hasActivity ? (
          <div className="flex h-[240px] items-center justify-center rounded-sm border border-dashed border-elevation-subtle-soft">
            <p className="content-base text-default-secondary">{t_i18n("No activity in this window.")}</p>
          </div>
        ) : (
          <>
          <ul className="mb-2 flex items-center gap-4 content-caption text-default-secondary" aria-hidden>
            {[
              { label: messagesLabel, color: EVALUATION_CHART_COLORS[0] },
              { label: usersLabel, color: EVALUATION_CHART_COLORS[1] },
            ].map((item) => (
              <li key={item.label} className="inline-flex items-center gap-1.5">
                <svg className="h-2 w-2" viewBox="0 0 8 8">
                  <circle cx="4" cy="4" r="4" fill={item.color} />
                </svg>
                {item.label}
              </li>
            ))}
          </ul>
          <div className="h-[240px]">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={daily} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                <CartesianGrid vertical={false} strokeDasharray="3 3" stroke="var(--border-elevation-subtle)" opacity={0.4} />
                <XAxis dataKey="date" tickFormatter={(value) => formatShortDate(value)} tick={TICK} stroke="var(--border-elevation-subtle)" minTickGap={16} />
                <YAxis allowDecimals={false} tick={TICK} stroke="var(--border-elevation-subtle)" width={40} />
                <Tooltip {...CHART_TOOLTIP_PROPS} labelFormatter={(label) => formatShortDate(String(label))} />
                <Area type="monotone" dataKey="messages" name={messagesLabel} stroke={EVALUATION_CHART_COLORS[0]} fill={EVALUATION_CHART_COLORS[0]} fillOpacity={0.2} />
                <Area type="monotone" dataKey="active_users" name={usersLabel} stroke={EVALUATION_CHART_COLORS[1]} fill={EVALUATION_CHART_COLORS[1]} fillOpacity={0.3} />
              </AreaChart>
            </ResponsiveContainer>
          </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}

/** A ranked message count: compact on the row, whole in its tooltip. */
function useMessagesText(): { format: (value: number) => string; exact: (value: number) => string } {
  const { t_i18n } = useFormatter();
  return {
    format: (value) =>
      t_i18n("{count, plural, one {{shown} message} other {{shown} messages}}", { count: value, shown: formatCompactNumber(value) }),
    exact: (value) => t_i18n("{count, plural, one {# message} other {# messages}}", { count: value }),
  };
}

function RankedUsersCard({ title, users, emptyLabel }: { title: string; users: AgentAdoptionUser[]; emptyLabel: string }) {
  const { t_i18n } = useFormatter();
  const messages = useMessagesText();
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="content-base">{t_i18n(title)}</CardTitle>
      </CardHeader>
      <CardContent>
        <RankedBars
          items={users.slice(0, RANKED_CARD_SIZE).map((user) => ({
            key: user.user_id,
            label: user.name,
            title: user.email ?? user.name,
            value: user.messages,
            detail: t_i18n("{count, plural, one {# conversation} other {# conversations}}", { count: user.conversations }),
          }))}
          {...messages}
          emptyLabel={t_i18n(emptyLabel)}
        />
      </CardContent>
    </Card>
  );
}

function NotUsingCard({ adoption }: { adoption: AgentAdoption }) {
  const { t_i18n } = useFormatter();
  const count = adoption.inactive_users_count;
  const listed = adoption.inactive_users;
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="content-base">{t_i18n("Not using it")}</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="content-compact text-default-secondary">
          {adoption.audience_scope === "company"
            ? t_i18n("Every user may use this agent: {count, plural, one {# has} other {# have}} not used it in this window.", { count })
            : t_i18n("{count, plural, one {# person with access has} other {# people with access have}} not used it in this window.", { count })}
        </p>
        {listed.length > 0 && (
          <ul className="max-h-56 space-y-1.5 overflow-y-auto" data-testid="adoption-not-using">
            {listed.map((user) => (
              <li key={user.user_id} className="flex items-center justify-between gap-3 content-compact">
                <TruncatedText text={user.name} tip={user.email ?? undefined} />
                <span className="shrink-0 text-default-secondary">
                  {user.last_active_at
                    ? t_i18n("Last used {date}", { date: formatShortDate(user.last_active_at) })
                    : t_i18n("Never used")}
                </span>
              </li>
            ))}
          </ul>
        )}
        {count > listed.length && listed.length > 0 && (
          <p className="content-caption text-default-secondary">{t_i18n("And {count} more.", { count: count - listed.length })}</p>
        )}
      </CardContent>
    </Card>
  );
}

/**
 * The Adoption view of the agent Observability tab: who uses the agent and how
 * much over a window. People are ranked by activity only; spend stays a total
 * (per-user cost is a governance view of LLM Analytics).
 */
export function AdoptionTab({ agent }: { agent: Agent }) {
  const { t_i18n } = useFormatter();
  const [params, setParams] = useSearchParams();
  const period = readPeriod(params.get(PERIOD_URL_KEY));
  const costDataAvailable = useCostDataAvailability();
  const adoptionQuery = useAgentAdoption(agent.id, period, { refetchInterval: REFETCH_INTERVAL_SLOW });
  const summaryQuery = useTraceAnalyticsSummary(
    { period, agent_ids: [agent.id] },
    { enabled: !!agent.id, refetchInterval: REFETCH_INTERVAL_SLOW },
  );
  const userColumns = useUserColumns();

  const setPeriod = (next: AgentAdoptionPeriod) => {
    setParams(
      (current) => {
        const updated = new URLSearchParams(current);
        if (next === DEFAULT_PERIOD) updated.delete(PERIOD_URL_KEY);
        else updated.set(PERIOD_URL_KEY, next);
        return updated;
      },
      { replace: true },
    );
  };

  const adoption = adoptionQuery.data;
  const summary = summaryQuery.data;
  const previousLabel = t_i18n(PREVIOUS_PERIOD_LABELS[period]);
  const messages = useMessagesText();
  const costPerRequest = avgCostPerRequest(summary?.total_cost, summary?.trace_count);

  const periodPicker = (
    <div className="flex items-center gap-2">
      <Icon name="calendar-days" size={16} className="text-default-secondary" aria-hidden />
      <SegmentedFilter
        options={ADOPTION_PERIODS.map((key) => ({ key, label: PERIOD_LABELS[key] }))}
        value={period}
        onChange={setPeriod}
        ariaLabel={t_i18n("Time range")}
        selection="radio"
        testId="adoption-period"
      />
    </div>
  );

  if (adoptionQuery.isLoading && !adoption) {
    return (
      <div className="space-y-4">
        {periodPicker}
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {Array.from({ length: 9 }).map((_, index) => (
            <Skeleton key={index} className="h-[110px] w-full rounded-sm" />
          ))}
        </div>
        <Skeleton className="h-[240px] w-full rounded-sm" />
      </div>
    );
  }

  if (!adoption) {
    return (
      <div className="space-y-4">
        {periodPicker}
        <EmptyState
          icon={WARNING_GLYPH}
          title="Adoption data is unavailable"
          description="The adoption request failed. Try refreshing the page."
        />
      </div>
    );
  }

  const ratings = adoption.feedback_positive + adoption.feedback_negative;

  return (
    <div className="space-y-4">
      {periodPicker}

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <StatCard
          icon={USERS_GLYPH}
          label="Active users"
          value={adoption.active_users}
          subtitle={
            <span className="inline-flex flex-wrap items-center gap-1.5">
              {adoption.audience_scope === "company"
                ? t_i18n("Every user may use it")
                : t_i18n("of {count} with access", { count: formatCompactNumber(adoption.users_with_access) })}
              <DiffBadge current={adoption.active_users} previous={adoption.prev_active_users} label={previousLabel} />
            </span>
          }
        />
        <StatCard
          icon={RATE_GLYPH}
          label="Adoption rate"
          value={formatShare(adoption.adoption_rate)}
          subtitle={t_i18n("Of the users with access, active in the window")}
        />
        <StatCard
          icon={NEW_USERS_GLYPH}
          label="New users"
          value={adoption.new_users}
          subtitle={t_i18n("{count} stopped using it", { count: formatCompactNumber(adoption.lapsed_users) })}
        />
        <StatCard
          icon={NOT_USING_GLYPH}
          label="Not using it"
          value={adoption.inactive_users_count}
          subtitle={t_i18n("With access, no message in the window")}
        />
        <StatCard
          icon={MESSAGES_GLYPH}
          label="Messages"
          value={adoption.messages}
          subtitle={
            <span className="inline-flex flex-wrap items-center gap-1.5">
              {t_i18n("{count, plural, one {# conversation} other {# conversations}}", { count: adoption.conversations })}
              <DiffBadge current={adoption.messages} previous={adoption.prev_messages} label={previousLabel} />
            </span>
          }
        />
        <StatCard
          icon={MESSAGES_GLYPH}
          label="Avg messages / user"
          value={formatAverage(adoption.avg_messages_per_user)}
          subtitle={
            adoption.anonymous_messages > 0
              ? t_i18n("{count, plural, one {Plus # anonymous message} other {Plus # anonymous messages}}", { count: adoption.anonymous_messages })
              : t_i18n("Messages of identified users")
          }
        />
        <StatCard
          icon={FEEDBACK_GLYPH}
          label="Satisfaction"
          value={formatShare(adoption.satisfaction_rate)}
          subtitle={t_i18n("{ratings, plural, one {# rating} other {# ratings}}, {comments, plural, one {# comment} other {# comments}}", {
            ratings,
            comments: adoption.feedback_comments,
          })}
        />
        <StatCard
          icon={COST_GLYPH}
          label="Avg cost / request"
          value={costDataAvailable ? (costPerRequest === null ? "—" : formatCompactCost(costPerRequest)) : <MaskedCost className="inline-flex" />}
          exact={costDataAvailable ? exactCompactCost(costPerRequest) : undefined}
          subtitle={
            costDataAvailable && summary
              ? t_i18n("{cost} over {count} requests", { cost: formatCompactCost(summary.total_cost), count: formatCompactNumber(summary.trace_count) })
              : t_i18n("LLM cost of the agent's traces")
          }
        />
        <StatCard
          icon={EXECUTIONS_GLYPH}
          label="Agentic executions"
          value={adoption.agentic_executions}
          exact={exactMetricValue(adoption.agentic_executions)}
          subtitle={t_i18n("Since {date} (whole quota periods)", { date: formatShortDate(adoption.agentic_executions_since) })}
        />
      </div>

      <section className="space-y-2">
        <h3 className="content-base font-medium text-default-secondary">{t_i18n("Daily activity")}</h3>
        <DailyActivityChart daily={adoption.daily} />
      </section>

      {/* Three columns only where a row still has room for the name beside its two figures. */}
      <div className="grid gap-4 2xl:grid-cols-3">
        <RankedUsersCard title="Top users" users={adoption.top_users} emptyLabel="No user in this window." />
        <RankedUsersCard title="Least active users" users={adoption.least_active_users} emptyLabel="No user in this window." />
        <NotUsingCard adoption={adoption} />
      </div>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="content-base">{t_i18n("Channels")}</CardTitle>
        </CardHeader>
        <CardContent>
          <RankedBars
            items={adoption.channels.map((row) => ({
              key: row.channel,
              label: t_i18n(CHANNEL_TYPE_LABELS[row.channel] ?? row.channel),
              value: row.messages,
              detail: t_i18n("{count, plural, one {# user} other {# users}}", { count: row.users }),
            }))}
            {...messages}
            total={adoption.messages + adoption.anonymous_messages}
            emptyLabel={t_i18n("No activity in this window.")}
          />
        </CardContent>
      </Card>

      <section className="space-y-2">
        <h3 className="content-base font-medium text-default-secondary">{t_i18n("Users")}</h3>
        <DataTable
          rows={adoption.users}
          columns={userColumns}
          rowKey={(row) => row.user_id}
          defaultSort={{ key: "messages", direction: "desc" }}
          searchFields={(row) => [row.name, row.email]}
          searchPlaceholder={t_i18n("Search users...")}
          noFilters="One row per active user of the window: the search and the sort are the narrowing it needs."
          urlKey="au_"
          storageKey="agent-observability-adoption-users"
          isError={adoptionQuery.isError}
          onRetry={() => void adoptionQuery.refetch()}
          emptyLabel={t_i18n("No user in this window.")}
        />
      </section>
    </div>
  );
}
