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

/**
 * The Overview's two cost cards: what the evaluation has cost so far, and what its last
 * finished batch cost, with its trend against the batch finished before it. Read from
 * `GET /evaluations/{id}/cost-summary`, which adds the runs up as the Activity tab's Cost
 * column does; hidden where the deployment hides cost data.
 */
import type { ComponentProps } from "react";
import { Icon } from "@filigran/design-system";
import { DiffBadge } from "@/components/ui/diff-badge";
import { InfoLabel } from "@/components/ui/info-tip";
import { StatCard } from "@/components/ui/stat-card";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useEvaluationCostSummary } from "@/hooks/api/useEvaluationApi";
import { useCostDataAvailability } from "@/hooks/useCostDataAvailability";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { EVALUATION_TRIGGER_LABELS } from "@/lib/constants";
import { formatTimeAgo } from "@/lib/relative-time";
import { exactCost, formatCost } from "@/lib/trace-utils";
import type { EvaluationLlmCost } from "@/types";

/** The cards' explanations, read by `t_i18n`. @i18n-keys */
const COST_CARD_NOTES = {
  total:
    "Estimated cost of the agent's LLM calls over every finished run of this evaluation, placebo comparison runs included. The judge is not included.",
  lastBatch:
    "The latest batch none of whose runs is still going, as the Activity tab lists them: the runs launched together. Compared with the batch finished before it.",
  partial: "Only {priced} of the {entries} entries counted have a recorded cost: the total adds up those.",
} as const;

/** A card glyph, rendered by the library <Icon name> (no direct lucide-react import). */
const cardGlyph = (name: ComponentProps<typeof Icon>["name"]) =>
  (({ className }: { className?: string }) => <Icon name={name} size={16} className={className} aria-hidden />) as unknown as ComponentProps<
    typeof StatCard
  >["icon"];
// The library has no coin: a price tag for the cost, a stack for the batch.
const TotalGlyph = cardGlyph("tag");
const BatchGlyph = cardGlyph("layers");

/** The change from `previous` to `current` as a ratio, or `null` when there is no base to read it against. */
function costChange(current: number | null, previous: number | null | undefined): number | null {
  if (current === null || previous === null || previous === undefined || previous <= 0) return null;
  return (current - previous) / previous;
}

/** A change as a signed whole percent ("+12%", "-8%", "0%"). The sign stays outside the
 *  shared formatter, as `DiffBadge` adds it outside its own, and follows the rounded figure. */
function signedPercent(change: number, percent: (rate: number) => string): string {
  const rounded = Math.round(Math.abs(change) * 100);
  const sign = rounded === 0 ? "" : change > 0 ? "+" : "-";
  return `${sign}${percent(Math.abs(change))}`;
}

export function EvaluationCostCards({ evaluationId }: { evaluationId: string }) {
  // A deployment that hides cost data gets no card, rather than two masked figures.
  if (!useCostDataAvailability()) return null;
  return <CostCards evaluationId={evaluationId} />;
}

function CostCards({ evaluationId }: { evaluationId: string }) {
  const { t_i18n, intl } = useFormatter();
  const nf = useNumberFormat();
  const { data } = useEvaluationCostSummary(evaluationId);
  if (!data || data.masked || !data.total || data.runs === 0) return null;

  const amount = (cost: EvaluationLlmCost) => (cost.total === null ? t_i18n("N/A") : formatCost(cost.total, intl.locale));
  const partialNote = (cost: EvaluationLlmCost) =>
    cost.total !== null && cost.priced_entries < cost.entries ? (
      <p className="content-caption text-default-secondary">
        {t_i18n(COST_CARD_NOTES.partial, { priced: cost.priced_entries, entries: cost.entries })}
      </p>
    ) : null;

  const total = data.total;
  const average = (total.total ?? 0) / data.runs;
  const last = data.last_batch;
  const previous = data.previous_batch;
  const change = last ? costChange(last.cost.total, previous?.cost.total) : null;

  return (
    <div className="grid gap-4 md:grid-cols-2">
      <StatCard
        icon={TotalGlyph}
        label="Total cost"
        value={amount(total)}
        exact={exactCost(total.total, intl.locale)}
        subtitle={
          <InfoLabel content={t_i18n(COST_CARD_NOTES.total)}>
            {t_i18n("{count, plural, one {# finished run} other {# finished runs}}", { count: data.runs })}
          </InfoLabel>
        }
        footer={
          <div className="space-y-1">
            {total.total !== null && (
              <TruncatedText
                text={t_i18n("{cost} per run on average", { cost: formatCost(average, intl.locale) })}
                full={t_i18n("{cost} per run on average", { cost: exactCost(average, intl.locale) ?? formatCost(average, intl.locale) })}
                className="w-fit max-w-full content-caption text-default-secondary"
              />
            )}
            {partialNote(total) ?? (total.total === null && (
              <p className="content-caption text-default-secondary">{t_i18n("No finished run has a recorded cost: its model may have no price.")}</p>
            ))}
          </div>
        }
      />
      <StatCard
        icon={BatchGlyph}
        label="Last batch cost"
        value={last ? amount(last.cost) : t_i18n("N/A")}
        exact={last ? exactCost(last.cost.total, intl.locale) : undefined}
        subtitle={
          last ? (
            <InfoLabel content={t_i18n(COST_CARD_NOTES.lastBatch)}>
              {t_i18n("{trigger}, {time}, {count, plural, one {# run} other {# runs}}", {
                trigger: t_i18n(EVALUATION_TRIGGER_LABELS[last.trigger_reason] || last.trigger_reason),
                time: formatTimeAgo(intl, last.started_at),
                count: last.runs,
              })}
            </InfoLabel>
          ) : (
            t_i18n("No batch has finished yet")
          )
        }
        footer={
          <div className="space-y-1">
            {last?.cost.total != null && previous?.cost.total != null ? (
              <div className="flex flex-wrap items-center gap-1.5">
                {/* Warmer is dearer: a batch that cost more than the one before reads red. */}
                <DiffBadge
                  current={last.cost.total}
                  previous={previous.cost.total}
                  label={t_i18n("in the previous batch")}
                  invertColor
                  formatter={(value) => formatCost(value, intl.locale)}
                  exact={(value) => exactCost(value, intl.locale) ?? formatCost(value, intl.locale)}
                />
                <span className="content-caption text-default-secondary">
                  {change === null
                    ? t_i18n("vs the previous batch")
                    : t_i18n("{change} vs the previous batch", {
                        change: signedPercent(change, nf.percent),
                      })}
                </span>
              </div>
            ) : (
              <p className="content-caption text-default-secondary">
                {!previous
                  ? t_i18n("No earlier finished batch to compare with")
                  : t_i18n("No trend: one of the two batches has no recorded cost")}
              </p>
            )}
            {last && partialNote(last.cost)}
          </div>
        }
      />
    </div>
  );
}
