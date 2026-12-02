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
 * One training curve card: several lines over steps (or seconds), two axes at
 * most. The loss card draws the raw loss faint and its smoothed line on top,
 * as TensorBoard and LLaMA-Factory do.
 */
import type { ComponentProps } from "react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { ChartCard, ChartPlaceholder } from "@/components/ui/charts/chart-card";
import { CHART_TOOLTIP_PROPS } from "@/components/ui/charts/chart-tooltip";
import { EVALUATION_CHART_COLORS } from "@/lib/constants";
import { formatMetric } from "@/lib/evaluation-training";

const TICK = { fill: "var(--text-default-secondary)", fontSize: 11 };

export interface ChartSeries {
  key: string;
  /** Already translated. */
  label: string;
  color?: string;
  /** Drawn faint and thin: the raw line under its smoothed one. */
  faint?: boolean;
  dashed?: boolean;
  axis?: "left" | "right";
}

export function TrainingMetricChart({
  title,
  icon,
  hint,
  data,
  xKey = "step",
  xFormatter,
  series,
  yFormatter = formatMetric,
  rightFormatter = formatMetric,
  empty,
  summary,
}: {
  title: string;
  icon: ComponentProps<typeof ChartCard>["icon"];
  hint?: string;
  data: Record<string, number | null>[];
  xKey?: string;
  xFormatter?: (value: number) => string;
  series: ChartSeries[];
  yFormatter?: (value: number) => string;
  rightFormatter?: (value: number) => string;
  /** Already translated: shown while no point has a value. */
  empty: string;
  summary?: React.ReactNode;
}) {
  const present = series.filter((s) => data.some((point) => typeof point[s.key] === "number"));
  const hasRight = present.some((s) => s.axis === "right");
  const leftDomain = axisDomain(data, present.filter((s) => s.axis !== "right"));
  const rightDomain = axisDomain(data, present.filter((s) => s.axis === "right"));
  return (
    <ChartCard title={title} icon={icon} hint={hint} summary={summary}>
      {present.length === 0 ? (
        <ChartPlaceholder>{empty}</ChartPlaceholder>
      ) : (
        <div className="h-[260px]" role="img" aria-label={title}>
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={data} margin={{ top: 8, right: hasRight ? 0 : 12, left: 0, bottom: 0 }}>
              <CartesianGrid vertical={false} strokeDasharray="3 3" stroke="var(--border-elevation-subtle)" opacity={0.4} />
              <XAxis
                dataKey={xKey}
                type="number"
                domain={["dataMin", "dataMax"]}
                tick={TICK}
                stroke="var(--border-elevation-subtle)"
                tickFormatter={(value) => (xFormatter ? xFormatter(Number(value)) : String(value))}
                minTickGap={16}
              />
              <YAxis yAxisId="left" tick={TICK} stroke="var(--border-elevation-subtle)" width={56} tickFormatter={(v) => yFormatter(Number(v))} domain={leftDomain} />
              {hasRight && (
                <YAxis yAxisId="right" orientation="right" tick={TICK} stroke="var(--border-elevation-subtle)" width={56} tickFormatter={(v) => rightFormatter(Number(v))} domain={rightDomain} />
              )}
              <Tooltip
                {...CHART_TOOLTIP_PROPS}
                labelFormatter={(label) => (xFormatter ? xFormatter(Number(label)) : String(label))}
                formatter={(value, name) => {
                  const s = present.find((p) => p.label === name);
                  const format = s?.axis === "right" ? rightFormatter : yFormatter;
                  return [format(Number(value)), String(name)];
                }}
              />
              {present.length > 1 && <Legend wrapperStyle={{ fontSize: 11 }} iconSize={10} />}
              {present.map((s, index) => {
                const color = s.color ?? EVALUATION_CHART_COLORS[index % EVALUATION_CHART_COLORS.length];
                return (
                  <Line
                    key={s.key}
                    yAxisId={s.axis ?? "left"}
                    type="monotone"
                    dataKey={s.key}
                    name={s.label}
                    stroke={color}
                    strokeOpacity={s.faint ? 0.3 : 1}
                    strokeWidth={s.faint ? 1 : 2}
                    strokeDasharray={s.dashed ? "5 4" : undefined}
                    dot={false}
                    connectNulls
                    isAnimationActive={false}
                  />
                );
              })}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
    </ChartCard>
  );
}

/**
 * The Y domain of an axis: recharts' own, except for a flat series (one point,
 * a constant value, or values equal up to float rounding), whose range recharts spreads into identical ticks. Those
 * share a React key, and the stale labels stay drawn once the range opens up.
 */
function axisDomain(data: Record<string, unknown>[], series: ChartSeries[]): [number, number] | ["auto", "auto"] {
  let min = Infinity;
  let max = -Infinity;
  for (const point of data) {
    for (const s of series) {
      const value = point[s.key];
      if (typeof value === "number" && Number.isFinite(value)) {
        min = Math.min(min, value);
        max = Math.max(max, value);
      }
    }
  }
  if (!Number.isFinite(min)) return ["auto", "auto"];
  // Flat within float rounding: a smoothed value equal to the raw one up to the
  // last bit still spreads into identical ticks.
  const scale = Math.max(Math.abs(min), Math.abs(max));
  if (max - min > scale * 1e-9) return ["auto", "auto"];
  const pad = scale * 0.05 || 1;
  const mid = (min + max) / 2;
  return [mid - pad, mid + pad];
}
