import { lazy, Suspense, useState } from "react";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CompactFigure } from "@/components/ui/compact-figure";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { PageSkeleton } from "@/components/ui/skeleton";
import { StatCard } from "@/components/ui/stat-card";
import { statCardGlyph as glyph } from "@/components/ui/stat-card-glyph";
import { useGatewayUsage, useGatewayUsageOverview } from "@/hooks/api/useAiGatewayUsageApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import type { GatewayModelUsage, GatewayUsageScope, Integration } from "@/types";
import { USAGE_SCOPE_LABELS, USAGE_WINDOWS, costSeries, errorShare, readableScopes } from "./gateway-usage";
import { Count, GatewayErrorNote } from "./gateway-usage-shared";

const CostOverTimeChart = lazy(() => import("@/components/ui/charts/cost-over-time-chart"));

const REQUESTS_GLYPH = glyph("activity");
const ERRORS_GLYPH = glyph("triangle-alert");
const INPUT_GLYPH = glyph("download");
const OUTPUT_GLYPH = glyph("upload");
const COST_GLYPH = glyph("landmark");

const MODEL_FILTERS: DataTableFilter<GatewayModelUsage>[] = [
  { key: "provider", label: "Provider", values: (m) => (m.provider ? [m.provider] : []) },
];

function ModelCost({ value }: { value: number | null }) {
  const nf = useNumberFormat();
  if (value === null) return <span className="text-default-secondary">—</span>;
  return <CompactFigure exact={nf.exactMoney(value)} className="font-medium">{nf.money(value)}</CompactFigure>;
}

const tokenColumn = (key: "input_tokens" | "output_tokens" | "cached_input_tokens", header: string): DataTableColumn<GatewayModelUsage> => ({
  key,
  header,
  align: "right",
  hideable: true,
  cell: (m) => <Count value={m[key]} />,
  sortValue: (m) => m[key],
  csv: (m) => m[key],
});

const MODEL_COLUMNS: DataTableColumn<GatewayModelUsage>[] = [
  {
    key: "model",
    header: "Model",
    cell: (m) => <span className="whitespace-nowrap font-mono-plex">{m.model ?? "—"}</span>,
    sortValue: (m) => (m.model ?? "").toLowerCase(),
    firstSort: "asc",
    csv: (m) => m.model,
  },
  {
    key: "provider",
    header: "Provider",
    hideable: true,
    cell: (m) => <span className="text-default-secondary">{m.provider ?? "—"}</span>,
    sortValue: (m) => (m.provider ?? "").toLowerCase(),
    csv: (m) => m.provider,
  },
  {
    key: "requests",
    header: "Requests",
    align: "right",
    cell: (m) => <Count value={m.requests} />,
    sortValue: (m) => m.requests,
    csv: (m) => m.requests,
  },
  {
    key: "errors",
    header: "Errors",
    align: "right",
    hideable: true,
    cell: (m) => <Count value={m.errors} />,
    sortValue: (m) => m.errors,
    csv: (m) => m.errors,
  },
  tokenColumn("input_tokens", "Input tokens"),
  tokenColumn("output_tokens", "Output tokens"),
  tokenColumn("cached_input_tokens", "Cached input tokens"),
  {
    key: "cost",
    header: "Cost",
    align: "right",
    cell: (m) => <ModelCost value={m.cost_usd} />,
    sortValue: (m) => m.cost_usd,
    csv: (m) => m.cost_usd,
  },
];

/** This platform's usage of the gateway, the reader's own or the whole platform's - sub-page under /integrations/:id/usage. */
export function GatewayUsageTab({ integration }: { integration: Integration }) {
  const { t_i18n } = useFormatter();
  const aiOff = useAiActionDisabled();
  const overview = useGatewayUsageOverview(integration.id, !aiOff);
  const scopes = overview.data ? readableScopes(overview.data) : [];
  const [picked, setPicked] = useState<GatewayUsageScope | null>(null);
  const scope = picked && scopes.includes(picked) ? picked : (scopes[0] ?? null);

  if (aiOff) return <AiDisabledNotice />;
  if (overview.isLoading) return <PageSkeleton cards={4} />;
  if (overview.error || !overview.data) {
    return <GatewayErrorNote message={(overview.error as Error | null)?.message ?? t_i18n("The AI Gateway usage could not be read.")} />;
  }
  if (scope === null) {
    return (
      <GatewayErrorNote
        message={t_i18n("This integration calls the AI Gateway with an API token, whose usage only the people who manage the integration can open.")}
      />
    );
  }
  return (
    <ScopedUsage
      integration={integration}
      gatewayUrl={overview.data.gateway_url}
      scopes={scopes}
      scope={scope}
      onScopeChange={setPicked}
    />
  );
}

function ScopedUsage({
  integration,
  gatewayUrl,
  scopes,
  scope,
  onScopeChange,
}: {
  integration: Integration;
  gatewayUrl: string;
  scopes: GatewayUsageScope[];
  scope: GatewayUsageScope;
  onScopeChange: (scope: GatewayUsageScope) => void;
}) {
  const { t_i18n } = useFormatter();
  const nf = useNumberFormat();
  const [days, setDays] = useState<number>(30);
  const usage = useGatewayUsage(integration.id, scope, days);
  const totals = usage.data?.totals;
  const share = totals ? errorShare(totals.requests, totals.errors) : null;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-wrap items-center gap-3">
          {scopes.length > 1 && (
            <SegmentedFilter<GatewayUsageScope>
              options={scopes.map((key) => ({ key, label: USAGE_SCOPE_LABELS[key] }))}
              value={scope}
              onChange={onScopeChange}
              ariaLabel={t_i18n("Scope")}
              selection="radio"
              testId="gateway-usage-scope"
            />
          )}
          <p className="min-w-0 break-all content-compact text-default-secondary">{gatewayUrl}</p>
        </div>
        <Select value={String(days)} onValueChange={(value) => setDays(Number(value))}>
          <SelectTrigger aria-label={t_i18n("Window")} className="w-40"><SelectValue /></SelectTrigger>
          <SelectContent>
            {USAGE_WINDOWS.map((window) => (
              <SelectItem key={window} value={String(window)}>{t_i18n("Last {days, plural, one {# day} other {# days}}", { days: window })}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {usage.isLoading ? (
        <PageSkeleton cards={4} />
      ) : usage.error || !usage.data || !totals ? (
        <GatewayErrorNote message={(usage.error as Error | null)?.message ?? t_i18n("The AI Gateway usage could not be read.")} />
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
            <StatCard
              icon={REQUESTS_GLYPH}
              label="Requests"
              value={nf.count(totals.requests)}
              exact={nf.exactCount(totals.requests)}
              subtitle={scope === "me" ? "Your calls through the gateway" : "Every call of this platform"}
            />
            <StatCard
              icon={ERRORS_GLYPH}
              label="Errors"
              value={nf.count(totals.errors)}
              exact={nf.exactCount(totals.errors)}
              subtitle={share === null ? "No request" : t_i18n("{share} of requests", { share: nf.percent(share) })}
            />
            <StatCard
              icon={INPUT_GLYPH}
              label="Input tokens"
              value={nf.count(totals.input_tokens)}
              exact={nf.exactCount(totals.input_tokens)}
              subtitle={t_i18n("{count} read from cache", { count: nf.count(totals.cached_input_tokens) })}
            />
            <StatCard icon={OUTPUT_GLYPH} label="Output tokens" value={nf.count(totals.output_tokens)} exact={nf.exactCount(totals.output_tokens)} subtitle="Generated by the models" />
            <StatCard
              icon={COST_GLYPH}
              label="Cost"
              value={totals.cost_usd === null ? "—" : nf.money(totals.cost_usd)}
              exact={totals.cost_usd === null ? undefined : nf.exactMoney(totals.cost_usd)}
              subtitle={totals.cost_usd === null ? "Not priced by the gateway" : "As priced by the gateway"}
            />
          </div>

          <Suspense fallback={<div className="h-[280px]" />}>
            <CostOverTimeChart series={costSeries(usage.data.by_day, t_i18n("Cost"))} costDataAvailable={totals.cost_usd !== null} />
          </Suspense>

          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="text-base">{t_i18n("Usage per model")}</CardTitle>
              <CardDescription>{t_i18n("The inference calls the gateway logged over the window, in UTC days, today included.")}</CardDescription>
            </CardHeader>
            <CardContent>
              <DataTable
                rows={usage.data.by_model}
                columns={MODEL_COLUMNS}
                rowKey={(m) => `${m.provider ?? ""}/${m.model ?? ""}`}
                defaultSort={{ key: "requests", direction: "desc" }}
                searchFields={(m) => [m.model ?? "", m.provider ?? ""]}
                searchPlaceholder={t_i18n("Search models...")}
                filters={MODEL_FILTERS}
                exportName="gateway-usage-by-model"
                urlKey="gwu_"
                storageKey="gateway-usage-by-model"
                emptyLabel={t_i18n("No activity yet")}
                rowTestId="gateway-usage-row"
              />
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}
