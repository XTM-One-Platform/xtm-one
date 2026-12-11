// SPDX-License-Identifier: Apache-2.0

/**
 * Sortable `<th>` — one visual idiom for every sortable table.
 *
 * Used by `EntityTable` (which sorts the rows it already holds) and by the
 * server-sorted observability tables (Traces, Trace Sessions), so a header
 * looks and behaves the same whether the sort happens in the browser or in SQL.
 * Non-sortable columns render the plain label through the same cell, keeping
 * padding and alignment identical across a row of headers.
 */
import type { CSSProperties, PointerEvent as ReactPointerEvent } from "react";
import { Icon } from "@filigran/design-system";
import type { SortDirection } from "@/lib/table-rows";
import { cn } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { InfoTip } from "@/components/ui/info-tip";
import { TruncatedText } from "@/components/ui/truncated-text";

export type { SortDirection };

interface TableSortHeaderProps {
  /** English header text — translated here, so callers pass the raw label. */
  label: string;
  /** Sort key for this column. Omit to render a plain, non-sortable header. */
  sortKey?: string;
  /** Key of the column the table is currently sorted on. */
  activeKey?: string | null;
  direction?: SortDirection;
  /** Called with this column's key on click. Required for a sortable header. */
  onSort?: (key: string) => void;
  align?: "left" | "right";
  className?: string;
  /** Inline style of the cell: a data table's fixed column width. */
  style?: CSSProperties;
  /** What the column means (already translated): an "i" beside the label explains it on hover or focus. */
  hint?: string;
  /** The column holds a required field (a row editor in edit mode): the label carries the required marker. */
  required?: boolean;
  /**
   * The label is cut with an ellipsis inside the column even without a width (a data
   * table's `layout="fixed"`, where the column with no width takes what is left).
   */
  truncate?: boolean;
  /**
   * A data table with a `fill` column: "fill" on that column (it takes the free width),
   * "fit" on every other one (it stays on one line). Drawn as `data-fill`, what tests read.
   */
  fill?: "fill" | "fit";
  /**
   * The column can be resized by dragging the right edge of its header (#4686, UX advisory A1):
   * `onResize` gets the new width in px while dragging (`final` on release), `onReset`
   * (double click on the edge) drops the user's width. The column chooser resets every column.
   */
  resize?: { onResize: (width: number, final: boolean) => void; onReset: () => void };
  /** The column stays at the left edge while the table scrolls sideways: drawn as `data-pinned`, what tests read. */
  pinned?: boolean;
  /** The label wraps on up to two lines in a column at most 10rem wide (a matrix of many columns, UX r1 B1 on #4756). */
  wrap?: boolean;
}

/** The narrowest a user can drag a column to: a header icon and two letters. */
export const MIN_COLUMN_WIDTH = 64;

export function TableSortHeader({
  label,
  sortKey,
  activeKey,
  direction = "asc",
  onSort,
  align = "left",
  className,
  style,
  hint,
  required = false,
  truncate = false,
  fill,
  resize,
  pinned = false,
  wrap = false,
}: TableSortHeaderProps) {
  const { t_i18n } = useFormatter();
  const sortable = !!sortKey && !!onSort;
  const isSorted = sortable && activeKey === sortKey;
  // Action columns carry no header — don't hand react-intl an empty id.
  const text = label ? t_i18n(label) : "";
  // A column of a fixed width (a data table's `layout="fixed"`) never lets its label
  // run into the next header (UX r3 B1 on #10581, "Knowledge BasesCreated"): a label
  // longer than the column, in any locale, ends with an ellipsis and is named whole by the
  // design-system tooltip on hover and focus, never a native title (UX r1 B4 on #10853).
  const fixed = !wrap && (truncate || style?.width !== undefined);
  const labelNode = fixed ? <TruncatedText text={text} /> : wrap ? <span className="line-clamp-2 min-w-0 break-words text-left">{text}</span> : text;
  const requiredMark = required && (
    <span className="ml-0.5 shrink-0 text-feedback-error-primary" aria-label={t_i18n("Required")}>
      *
    </span>
  );
  // The hint sits in the same row as the label and the sort glyph, never as a loose sibling
  // of the cell (retest of #10853, "Personnes" in a 112 px column): under a fixed width the
  // row shrinks the label first (its tooltip then names it) and the icons stay whole, where
  // the cell's own ellipsis used to clip the "i" instead.
  const hintNode = hint && <InfoTip content={hint} label={text} className="ml-1" />;
  // Drag the header's right edge: the width follows the pointer, kept on release.
  const startResize = (event: ReactPointerEvent<HTMLSpanElement>) => {
    const cell = event.currentTarget.parentElement;
    if (!resize || !cell) return;
    event.preventDefault();
    event.stopPropagation();
    const startX = event.clientX;
    const startWidth = cell.getBoundingClientRect().width;
    const widthAt = (x: number) => Math.max(MIN_COLUMN_WIDTH, Math.round(startWidth + x - startX));
    const move = (next: PointerEvent) => resize.onResize(widthAt(next.clientX), false);
    const up = (last: PointerEvent) => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      resize.onResize(widthAt(last.clientX), true);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  return (
    <th
      scope="col"
      style={style}
      data-fill={fill}
      data-pinned={pinned || undefined}
      data-wrap={wrap || undefined}
      aria-sort={isSorted ? (direction === "asc" ? "ascending" : "descending") : sortable ? "none" : undefined}
      className={cn(
        "font-medium px-4 py-2",
        wrap ? "min-w-[5rem] max-w-[10rem] whitespace-normal align-bottom" : "whitespace-nowrap",
        resize && "relative",
        fixed && "overflow-hidden text-ellipsis",
        align === "right" ? "text-right" : "text-left",
        className,
      )}
    >
      <span className="inline-flex max-w-full items-center">
        {sortable ? (
          <button
            type="button"
            onClick={() => onSort(sortKey)}
            className={cn(
              "inline-flex min-w-0 items-center gap-1 transition-colors hover:text-default-primary",
              isSorted && "text-default-primary",
            )}
          >
            {labelNode}
            {requiredMark}
            {isSorted ? (
              direction === "asc" ? <Icon name="arrow-up" size={16} className="shrink-0" /> : <Icon name="arrow-down" size={16} className="shrink-0" />
            ) : (
              <Icon name="chevrons-up-down" size={16} className="shrink-0 opacity-40" />
            )}
          </button>
        ) : fixed || wrap ? (
          <span className="inline-flex min-w-0 items-center">
            {labelNode}
            {requiredMark}
          </span>
        ) : (
          <>
            {text}
            {requiredMark}
          </>
        )}
        {hintNode}
      </span>
      {resize && (
        // A pointer affordance only, hidden from assistive technology so the header keeps its name;
        // the column chooser's "Reset column widths" is the keyboard path back to the defaults.
        <span
          aria-hidden="true"
          data-testid="column-resize-handle"
          onPointerDown={startResize}
          onDoubleClick={(event) => {
            event.stopPropagation();
            resize.onReset();
          }}
          onClick={(event) => event.stopPropagation()}
          className="absolute inset-y-0 right-0 w-1.5 cursor-col-resize touch-none select-none hover:bg-elevation-highlight"
        />
      )}
    </th>
  );
}
