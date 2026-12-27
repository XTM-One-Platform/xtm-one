// SPDX-License-Identifier: Apache-2.0

import { TrendingUp, TrendingDown, Equal } from "lucide-react";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { exactCount } from "@/lib/number-format";
import { cn, formatCompactNumber, uiLocale } from "@/lib/utils";

/**
 * DiffBadge — shows +N / -N / = compared to a previous period.
 *
 * Shared by the dashboards to keep their period comparisons visually consistent.
 * The tooltip names the previous value exactly, and the exact change too when
 * the badge rounds it (#6876): "+247,834", then "Was 1,000,000 vs previous 30 days".
 * Shape: the chip geometry (`rounded-sm`, a 1 px edge, `px-2`, #1333). The
 * edge is transparent: the tint is the boundary, and the edge keeps the box
 * the same size as an outlined Badge beside it.
 */
export function DiffBadge({
  current,
  previous,
  label,
  isPercent = false,
  invertColor = false,
  formatter,
  exact,
}: {
  current: number;
  previous: number;
  label: string;
  isPercent?: boolean;
  invertColor?: boolean;
  /**
   * Optional value formatter (the same one used for the KPI value). When set,
   * the diff magnitude and the tooltip's previous value are rendered through
   * it so a cost diff reads "+$552.06", a latency diff "+235ms", etc. The +/-
   * sign is added OUTSIDE the formatter so currency symbols and units stay
   * attached to the magnitude. Without it, diffs fall back to compact rounding.
   */
  formatter?: (value: number) => string;
  /** The unrounded text of a value, in the unit `formatter` writes. Needed only with a `formatter` that rounds. */
  exact?: (value: number) => string;
}) {
  const { t_i18n } = useFormatter();
  const diff = isPercent ? +(current - previous).toFixed(1) : current - previous;
  const isPositive = diff > 0;
  const isNeutral = diff === 0;
  // When invertColor is true, a positive diff is bad (red) and a negative diff is good (green).
  const isGood = invertColor ? !isPositive : isPositive;

  const formatValue = (value: number) =>
    formatter ? formatter(value) : isPercent ? `${value}%` : formatCompactNumber(value);
  const exactValue = (value: number) =>
    exact ? exact(value) : formatter || isPercent ? formatValue(value) : exactCount(uiLocale(), value);
  const signed = (magnitude: string) => `${isPositive ? "+" : "-"}${magnitude}`;
  const shownChange = signed(formatValue(Math.abs(diff)));
  const exactChange = signed(exactValue(Math.abs(diff)));
  const was = t_i18n("Was {value} {label}", { value: exactValue(previous), label });

  return (
    <Tip
      content={
        isNeutral || exactChange === shownChange ? (
          was
        ) : (
          <>
            {exactChange}
            <br />
            {was}
          </>
        )
      }
    >
      <span
        className={cn(
          "inline-flex items-center gap-0.5 content-caption font-medium rounded-sm border border-transparent px-2 py-0.5",
          isNeutral
            ? "bg-elevation-hover text-default-secondary"
            : isGood
            ? "bg-feedback-success-primary/10 text-feedback-success-primary"
            : "bg-feedback-error-primary/10 text-feedback-error-primary",
        )}
      >
        {isNeutral ? (
          <Equal className="h-2.5 w-2.5" />
        ) : isPositive ? (
          <TrendingUp className="h-2.5 w-2.5" />
        ) : (
          <TrendingDown className="h-2.5 w-2.5" />
        )}
        {!isNeutral && shownChange}
      </span>
    </Tip>
  );
}
