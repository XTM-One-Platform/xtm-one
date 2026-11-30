import { lazy, Suspense, useMemo, useState, type ComponentProps } from "react";
import { Icon, type IconName } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CompactFigure } from "@/components/ui/compact-figure";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { StatCard } from "@/components/ui/stat-card";
import { Tip } from "@/components/ui/tooltip";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { PageSkeleton } from "@/components/ui/skeleton";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import {
  useAbliterationCosts,
  useAbliterationOverview,
  useAbliterationUsage,
  useSetAbliterationSpendLimit,
} from "@/hooks/api/useAbliterationApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import type { AbliterationConsoleError, AbliterationCostGroup, AbliterationSpendLimit, AbliterationUsageRow, Integration } from "@/types";
import {
  COST_GROUP_LABELS,
  STANDING_LABELS,
  STANDING_TONES,
  WINDOWS,
  chartRows,
  parsedAmount,
  parsedPercent,
  spendShare,
} from "./abliteration-console";

const CostOverTimeChart = lazy(() => import("@/components/ui/charts/cost-over-time-chart"));

/** A StatCard glyph rendered by the library <Icon name>, as HealthOverviewTab does. */
const glyph = (name: IconName) =>
  (({ className }: { className?: string }) => <Icon name={name} size={16} className={className} aria-hidden />) as unknown as ComponentProps<
    typeof StatCard
  >["icon"];
const BALANCE_GLYPH = glyph("landmark");
const MONTH_GLYPH = glyph("calendar-days");
const OWED_GLYPH = glyph("scale");
const CREDITS_GLYPH = glyph("gem");

type NumberFormat = ReturnType<typeof useNumberFormat>;

/** A part of the page Abliteration refused: its fixed sentence (naming a missing permission), in place of the figures. */
export function ConsoleErrorNote({ error }: { error: AbliterationConsoleError | { message: string } }) {
  return (
    <p className="rounded-sm bg-feedback-error-primary/10 px-3 py-2 content-compact text-feedback-error-primary">{error.message}</p>
  );
}

/** Set, change or remove a monthly spend limit: the organization's, or a project's. */
export function SpendLimitDialog({
  open, title, current, busy, onClose, onSave, onRemove,
}: {
  open: boolean;
  title: string;
  current: AbliterationSpendLimit | null;
  busy: boolean;
  onClose: () => void;
  onSave: (amountUsd: number, alertPercent: number | null) => void;
  onRemove: () => void;
}) {
  const { t_i18n } = useFormatter();
  const [amount, setAmount] = useState(current?.amount_usd ? String(current.amount_usd) : "");
  const [alert, setAlert] = useState(current?.alert_threshold_percent != null ? String(current.alert_threshold_percent) : "");
  const parsed = parsedAmount(amount);
  const percent = parsedPercent(alert);
  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            {t_i18n("Abliteration stops serving requests once the month's spend reaches the limit. The change applies right away.")}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="abliteration-limit-amount">{t_i18n("Monthly limit (USD)")}</Label>
            <Input
              id="abliteration-limit-amount"
              aria-label={t_i18n("Monthly limit (USD)")}
              aria-describedby="abliteration-limit-amount-help"
              aria-invalid={(amount !== "" && parsed === "invalid") || undefined}
              inputMode="decimal"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
            />
            <p id="abliteration-limit-amount-help" className="content-caption text-default-secondary">
              {amount !== "" && parsed === "invalid"
                ? t_i18n("Enter an amount above 0, with at most 6 decimals.")
                : t_i18n("Counted from the first of each month (UTC).")}
            </p>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="abliteration-limit-alert">{t_i18n("Alert threshold (%)")}</Label>
            <Input
              id="abliteration-limit-alert"
              aria-label={t_i18n("Alert threshold (%)")}
              aria-describedby="abliteration-limit-alert-help"
              aria-invalid={percent === "invalid" || undefined}
              inputMode="decimal"
              placeholder={t_i18n("No alert")}
              value={alert}
              onChange={(e) => setAlert(e.target.value)}
            />
            <p id="abliteration-limit-alert-help" className="content-caption text-default-secondary">
              {t_i18n("Abliteration warns the organization's admins once this share of the limit is spent.")}
            </p>
          </div>
          <div className="flex justify-between gap-2">
            {current ? (
              <Button variant="ghost" onClick={onRemove} disabled={busy}>{t_i18n("Remove the limit")}</Button>
            ) : <span />}
            <div className="flex gap-2">
              <Button variant="ghost" onClick={onClose} disabled={busy}>{t_i18n("Cancel")}</Button>
              <Button
                disabled={busy || parsed === "invalid" || percent === "invalid"}
                onClick={() => parsed !== "invalid" && percent !== "invalid" && onSave(parsed, percent)}
              >
                {t_i18n("Save")}
              </Button>
            </div>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function usageColumns(nf: NumberFormat): DataTableColumn<AbliterationUsageRow>[] {
  const figure = (value: number) => <CompactFigure exact={nf.exactCount(value)}>{nf.count(value)}</CompactFigure>;
  return [
    {
      key: "model",
      header: "Model",
      width: 240,
      cell: (r) => (
        <Tip content={r.model}>
          <span className="block truncate font-mono-plex">{r.model}</span>
        </Tip>
      ),
      sortValue: (r) => r.model.toLowerCase(),
      firstSort: "asc",
      csv: (r) => r.model,
    },
    { key: "requests", header: "Requests", align: "right", cell: (r) => figure(r.requests), sortValue: (r) => r.requests, csv: (r) => r.requests },
    { key: "input", header: "Input tokens", align: "right", hideable: true, cell: (r) => figure(r.input_tokens), sortValue: (r) => r.input_tokens, csv: (r) => r.input_tokens },
    { key: "cached", header: "Cached input tokens", align: "right", hideable: true, hideBelow: "4xl", cell: (r) => figure(r.cached_input_tokens), sortValue: (r) => r.cached_input_tokens, csv: (r) => r.cached_input_tokens },
    { key: "output", header: "Output tokens", align: "right", hideable: true, cell: (r) => figure(r.output_tokens), sortValue: (r) => r.output_tokens, csv: (r) => r.output_tokens },
  ];
}

function SpendCard({ integration, days }: { integration: Integration; days: number }) {
  const { t_i18n } = useFormatter();
  const nf = useNumberFormat();
  const [groupBy, setGroupBy] = useState<AbliterationCostGroup>("total");
  const costs = useAbliterationCosts(integration.id, days, groupBy);
  const rows = useMemo(() => chartRows(costs.data?.series ?? []), [costs.data]);
  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1.5">
            <CardTitle className="flex items-center gap-2 text-base">
              <Icon name="chart-column" size={16} className="text-accent" />
              {t_i18n("Cost per day")}
            </CardTitle>
            <CardDescription>{t_i18n("What the organization spent each UTC day, across its projects.")}</CardDescription>
          </div>
          <Select value={groupBy} onValueChange={(value) => setGroupBy(value as AbliterationCostGroup)}>
            <SelectTrigger aria-label={t_i18n("Split the cost")} className="w-44"><SelectValue /></SelectTrigger>
            <SelectContent>
              {(Object.keys(COST_GROUP_LABELS) as AbliterationCostGroup[]).map((group) => (
                <SelectItem key={group} value={group}>{t_i18n(COST_GROUP_LABELS[group])}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {costs.error ? (
          <ConsoleErrorNote error={costs.error as Error} />
        ) : (
          <>
            {costs.data && (
              <p className="content-compact text-default-secondary">
                {t_i18n("{total} over the last {days, plural, one {# day} other {# days}}", {
                  total: nf.money(costs.data.total_usd),
                  days: costs.data.days,
                })}
              </p>
            )}
            <Suspense fallback={<div className="h-[280px]" />}>
              <CostOverTimeChart isLoading={costs.isLoading} series={rows} />
            </Suspense>
          </>
        )}
      </CardContent>
    </Card>
  );
}

function UsageCard({ integration, days }: { integration: Integration; days: number }) {
  const { t_i18n } = useFormatter();
  const nf = useNumberFormat();
  const usage = useAbliterationUsage(integration.id, days);
  const columns = useMemo(() => usageColumns(nf), [nf]);
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-base">
          <Icon name="activity" size={16} className="text-accent" />
          {t_i18n("Usage per model")}
        </CardTitle>
        <CardDescription>{t_i18n("Completion requests and tokens per model over the window, every project included.")}</CardDescription>
      </CardHeader>
      <CardContent>
        {usage.error ? (
          <ConsoleErrorNote error={usage.error as Error} />
        ) : (
          <DataTable
            rows={usage.data?.rows ?? []}
            columns={columns}
            layout="fixed"
            isLoading={usage.isLoading}
            rowKey={(r) => r.model}
            defaultSort={{ key: "requests", direction: "desc" }}
            searchFields={(r) => [r.model]}
            searchPlaceholder={t_i18n("Search models...")}
            noFilters="One row per model over the window: the search finds a model."
            exportName="abliteration-usage-by-model"
            urlKey="abu_"
            storageKey="abliteration-usage-by-model"
            emptyLabel={t_i18n("No usage in this window")}
          />
        )}
      </CardContent>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Abliteration usage - sub-page under /integrations/:id/usage: the balance, the
// monthly spend limit, the cost per day and the usage per model.
// ---------------------------------------------------------------------------
export function AbliterationUsageTab({ integration }: { integration: Integration }) {
  const { t_i18n } = useFormatter();
  const nf = useNumberFormat();
  const { toast } = useToast();
  const [ConfirmEl, confirm] = useConfirm();
  const aiOff = useAiActionDisabled();
  const overview = useAbliterationOverview(integration.id, !aiOff);
  const setLimit = useSetAbliterationSpendLimit(integration.id);
  const [days, setDays] = useState<number>(30);
  const [editing, setEditing] = useState(false);

  if (aiOff) return <AiDisabledNotice />;
  if (overview.isLoading) return <PageSkeleton cards={3} />;
  if (overview.error || !overview.data) {
    return <ConsoleErrorNote error={(overview.error as Error) ?? { message: t_i18n("The Abliteration organization could not be read.") }} />;
  }
  const data = overview.data;
  const limit = data.spend_limit;
  const share = spendShare(data.month_to_date_usd, limit?.amount_usd);
  const money = (value: number | null | undefined) => (value === null || value === undefined ? "—" : nf.money(value));
  const exactMoney = (value: number | null | undefined) => (value === null || value === undefined ? undefined : nf.exactMoney(value));
  const failed = (title: string) => (error: Error) => toast({ title: t_i18n(title), description: error.message, variant: "error" });

  const save = (amountUsd: number, alertThresholdPercent: number | null) =>
    setLimit.mutate(
      { projectId: null, amountUsd, alertThresholdPercent },
      {
        onSuccess: () => {
          setEditing(false);
          toast({ title: t_i18n("Spend limit saved"), variant: "success" });
        },
        onError: failed("The spend limit could not be saved"),
      },
    );
  const remove = async () => {
    const confirmed = await confirm({
      title: "Remove the organization's spend limit?",
      description: "Abliteration no longer stops requests at a monthly amount; the prepaid balance remains the only ceiling.",
      confirmLabel: "Remove",
    });
    if (!confirmed) return;
    setLimit.mutate(
      { projectId: null, amountUsd: null },
      {
        onSuccess: () => {
          setEditing(false);
          toast({ title: t_i18n("Spend limit removed"), variant: "success" });
        },
        onError: failed("The spend limit could not be removed"),
      },
    );
  };

  return (
    <div className="space-y-6">
      {ConfirmEl}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-base font-semibold">{data.organization?.name ?? t_i18n("Abliteration organization")}</h2>
          {data.balance?.standing_status && (
            <Badge variant={STANDING_TONES[data.balance.standing_status]}>{t_i18n(STANDING_LABELS[data.balance.standing_status])}</Badge>
          )}
        </div>
        <Select value={String(days)} onValueChange={(value) => setDays(Number(value))}>
          <SelectTrigger aria-label={t_i18n("Window")} className="w-40"><SelectValue /></SelectTrigger>
          <SelectContent>
            {WINDOWS.map((window) => (
              <SelectItem key={window} value={String(window)}>{t_i18n("Last {days, plural, one {# day} other {# days}}", { days: window })}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard icon={BALANCE_GLYPH} label="Available balance" value={money(data.balance?.available_usd)} exact={exactMoney(data.balance?.available_usd)}
          subtitle={data.balance ? t_i18n("{reserved} reserved", { reserved: money(data.balance.reserved_usd) }) : "Needs billing:read"} />
        <StatCard icon={MONTH_GLYPH} label="Spent this month" value={money(data.month_to_date_usd)} exact={exactMoney(data.month_to_date_usd)} subtitle="Since the 1st, UTC" />
        <StatCard icon={OWED_GLYPH} label="Owed" value={money(data.balance?.owed_usd)} exact={exactMoney(data.balance?.owed_usd)} subtitle="Beyond the prepaid balance" />
        <StatCard icon={CREDITS_GLYPH} label="Credits left" value={data.credits ? money(data.credits.remaining_usd) : "—"} exact={exactMoney(data.credits?.remaining_usd)}
          subtitle={data.credits ? t_i18n("{used} used of {total}", { used: money(data.credits.total_usage_usd), total: money(data.credits.total_credits_usd) })
            : data.has_project_key ? "Could not be read" : "Needs a Project API key"} />
      </div>
      {[data.organization_error, data.balance_error, data.month_to_date_error, data.credits_error]
        .filter((e): e is AbliterationConsoleError => !!e)
        .filter((e, i, all) => all.findIndex((o) => o.message === e.message) === i)
        .map((error) => <ConsoleErrorNote key={error.message} error={error} />)}

      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="space-y-1.5">
              <CardTitle className="flex items-center gap-2 text-base">
                <Icon name="sliders-horizontal" size={16} className="text-accent" />
                {t_i18n("Monthly spend limit")}
              </CardTitle>
              <CardDescription>{t_i18n("The organization's ceiling for the month, across every project.")}</CardDescription>
            </div>
            {data.can_manage_account && !data.spend_limit_error && (
              <Button variant="secondary" size="sm" onClick={() => setEditing(true)}>
                {limit ? t_i18n("Change") : t_i18n("Set a limit")}
              </Button>
            )}
          </div>
        </CardHeader>
        <CardContent className="space-y-2 content-base">
          {data.spend_limit_error ? (
            <ConsoleErrorNote error={data.spend_limit_error} />
          ) : !limit ? (
            <p className="content-compact text-default-secondary">{t_i18n("No monthly limit: the prepaid balance is the only ceiling.")}</p>
          ) : (
            <>
              <div className="flex justify-between content-compact">
                <span className="text-default-secondary">
                  {limit.alert_threshold_percent != null
                    ? t_i18n("Alert at {percent}%", { percent: limit.alert_threshold_percent })
                    : t_i18n("No alert")}
                </span>
                <span>{t_i18n("{spent} of {limit}", { spent: money(data.month_to_date_usd), limit: money(limit.amount_usd) })}</span>
              </div>
              <div className="h-2 overflow-hidden rounded-full bg-elevation-hover">
                <div
                  className={share !== null && share >= 90 ? "h-full bg-feedback-error-primary" : share !== null && share >= 70 ? "h-full bg-feedback-alert-primary" : "h-full bg-accent"}
                  style={{ width: `${share ?? 0}%` }}
                />
              </div>
            </>
          )}
          {!data.can_manage_account && (
            <p className="content-caption text-default-secondary">
              {t_i18n("Only the holder of this account changes its limits: an admin for a company-managed integration, its owner otherwise.")}
            </p>
          )}
        </CardContent>
      </Card>
      {editing && (
        <SpendLimitDialog
          open
          title={t_i18n("Organization spend limit")}
          current={limit}
          busy={setLimit.isPending}
          onClose={() => setEditing(false)}
          onSave={save}
          onRemove={remove}
        />
      )}

      <SpendCard integration={integration} days={days} />
      <UsageCard integration={integration} days={days} />
    </div>
  );
}
