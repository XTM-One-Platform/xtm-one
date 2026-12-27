/**
 * A ranking drawn as bars with their figures: label, value and share
 * on every row, the bar under it scaled to the largest - read at a glance,
 * no hover needed. The AI Adoption "Top" cards' rows, for any ranking.
 */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { formatShare } from "@/lib/number-format";
import { cn } from "@/lib/utils";

export interface RankedBarItem {
  key: string;
  label: ReactNode;
  /** Shown on hover of the label, for one the row truncates. */
  title?: string;
  value: number;
  /** A figure beside the value (a count, a unit price). */
  detail?: string;
  /** The unrounded text of `detail`: where the two differ, a tooltip shows it as it does for the value. */
  detailExact?: string;
  onClick?: () => void;
  /** The page the row opens: a link, keyboard reachable. Wins over `onClick`. */
  href?: string;
  /** A chip after the label (a status: deleted, disabled). */
  badge?: ReactNode;
  /** Marks a row the page's filters already hold. */
  active?: boolean;
}

interface RankedBarsProps {
  items: RankedBarItem[];
  format: (value: number) => string;
  /**
   * The unrounded text of a value, in the unit `format` writes. Where it differs
   * from the drawn figure, a tooltip shows it on hover of the figure and on
   * keyboard focus of the row.
   */
  exact: (value: number) => string;
  /** What the shares are of; omitted = no share column. */
  total?: number;
  /** The bar colour class (a `bg-*` token). */
  barClassName?: string;
  /** Already translated. */
  emptyLabel: string;
}

export function RankedBars({ items, format, exact, total, barClassName = "bg-accent", emptyLabel }: RankedBarsProps) {
  const { locale } = useFormatter();
  if (items.length === 0) {
    return <p className="py-8 text-center content-compact text-default-secondary">{emptyLabel}</p>;
  }
  const max = Math.max(...items.map((item) => item.value), 0) || 1;
  return (
    <ol className="space-y-2.5">
      {items.map((item, index) => {
        const share = total && total > 0 ? item.value / total : null;
        const interactive = Boolean(item.href || item.onClick);
        const shown = format(item.value);
        const whole = exact(item.value);
        // An inert row with a rounded figure is a tab stop itself: one stop, its tooltip naming every rounded figure.
        const inertStop = !interactive && (shown !== whole || Boolean(item.detail && item.detailExact && item.detail !== item.detailExact));
        const focusable = interactive || inertStop;
        const rowClassName = cn(
          "group block w-full space-y-1 rounded-sm text-left",
          focusable && "outline-none focus-visible:ring-2 focus-visible:ring-focus",
          interactive && "cursor-pointer hover:bg-elevation-hover",
        );
        const content = (
          <>
              <div className="flex items-center justify-between gap-3 px-0.5">
                <span className="flex min-w-0 items-center gap-2">
                  <span className="w-4 shrink-0 text-right content-caption text-default-disabled tabular-nums">{index + 1}</span>
                  {/* The full label on the truncated element itself: a Tip on a
                      span inside the row link never opened, and left no title. A title
                      never shows on keyboard focus, so a focused row unfolds its label. */}
                  <span
                    title={item.title || undefined}
                    className={cn(
                      "truncate content-compact font-medium",
                      focusable && "group-focus-visible:whitespace-normal group-focus-visible:break-words",
                      item.active && "text-accent",
                    )}
                  >
                    {item.label}
                  </span>
                  {item.badge}
                </span>
                <span className="flex shrink-0 items-baseline gap-2 tabular-nums">
                  {/* Both open on the row's own focus, in one tooltip; each opens its own on hover. */}
                  {item.detail && (
                    <TruncatedText text={item.detail} full={item.detailExact} className="content-caption text-default-secondary" />
                  )}
                  <TruncatedText text={shown} full={whole} className="content-compact font-semibold text-default-primary" />
                  {share !== null && (
                    <span className="w-12 text-right content-caption text-default-secondary">
                      {formatShare(locale, share)}
                    </span>
                  )}
                </span>
              </div>
              <div className="ml-6 h-1.5 rounded-full bg-elevation-hover" aria-hidden>
                <div
                  className={cn("h-1.5 rounded-full transition-all duration-700", barClassName)}
                  style={{ width: `${Math.max(1, (item.value / max) * 100)}%` }}
                />
              </div>
          </>
        );
        return (
          <li key={item.key}>
            {item.href ? (
              <Link to={item.href} className={rowClassName}>
                {content}
              </Link>
            ) : item.onClick ? (
              <button type="button" onClick={item.onClick} className={rowClassName}>
                {content}
              </button>
            ) : (
              <div className={rowClassName} tabIndex={inertStop ? 0 : undefined}>
                {content}
              </div>
            )}
          </li>
        );
      })}
    </ol>
  );
}
