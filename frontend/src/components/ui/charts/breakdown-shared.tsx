import type { ReactNode } from "react";
import { CompactFigure } from "@/components/ui/compact-figure";
import { MaskedCost } from "@/components/ui/masked-cost";
import { Tip } from "@/components/ui/tooltip";
import { formatShare } from "@/lib/number-format";
import { cn, uiLocale } from "@/lib/utils";
import { exactCount, exactLatency, exactUsd, formatCount, formatLatency, formatUsd } from "@/pages/analytics/format";

/** A count cell (traces, tokens, errors): compact, the whole count on hover. */
export function CountValue({ value }: { value: number }) {
  return <CompactFigure exact={exactCount(value)}>{formatCount(value)}</CompactFigure>;
}

/** A duration cell: seconds or minutes, the milliseconds on hover. */
export function LatencyValue({ value }: { value: number | null }) {
  return value === null ? <>{formatLatency(value)}</> : <CompactFigure exact={exactLatency(value)}>{formatLatency(value)}</CompactFigure>;
}

/** A cost cell, on the compact scale of the LLM Analytics figures, the exact amount on hover; the CSV keeps the raw amount. */
export function CostValue({ value, available }: { value: number; available: boolean }) {
  return available ? <CompactFigure exact={exactUsd(value)}>{formatUsd(value)}</CompactFigure> : <MaskedCost className="inline-flex" />;
}

/** Text whose explanation lives in a tooltip, reachable from the keyboard as well as on hover. */
export function HintText({ hint, className, children }: { hint: ReactNode; className?: string; children: ReactNode }) {
  return (
    <Tip content={hint}>
      <span
        tabIndex={0}
        className={cn("cursor-help rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-focus", className)}
      >
        {children}
      </span>
    </Tip>
  );
}

/** One row's share of the window's total cost: a bar plus the percentage. */
export function CostShare({ cost, totalCost, available }: { cost: number; totalCost: number; available: boolean }) {
  if (!available) return <MaskedCost className="inline-flex" />;
  const percent = totalCost > 0 ? Math.min(100, (cost / totalCost) * 100) : 0;
  return (
    <div className="flex items-center justify-end gap-2">
      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-elevation-hover" aria-hidden="true">
        <div className="h-full rounded-full bg-elevation-highlight" style={{ width: `${percent}%` }} />
      </div>
      <span className="min-w-11 whitespace-nowrap text-right tabular-nums">{formatShare(uiLocale(), percent / 100)}</span>
    </div>
  );
}
