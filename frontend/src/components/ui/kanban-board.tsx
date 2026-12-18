// SPDX-License-Identifier: Apache-2.0

/**
 * A Kanban board: columns of cards, scrolled sideways inside the view, never
 * the page. Shared by the CTEM Cases Kanban (dev-docs/ctem-cases.md 7.2) and
 * the Training planning board (dev-docs/training.md > Planning board).
 *
 * The caller owns the columns (their order and cards), each column's header and
 * each card's body; the board owns the layout, the counts, the empty column and
 * the drag. With `onMove`, a card dragged onto another column calls it with the
 * card and the target column's key: the caller decides (and explains) whether
 * the move happens. Without it, nothing is draggable.
 */
import { useState, type DragEvent, type ReactNode } from "react";
import { useFormatter } from "@/i18n";
import { CompactFigure } from "@/components/ui/compact-figure";
import { exactCount, formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";

/** The column surface, fixed per theme (contrast held by tests_unit/ctem-cases-board-contrast.test.ts). */
export const KANBAN_COLUMN_SURFACE = "bg-[var(--bg-elevation-default-layer-2)] light:bg-[var(--bg-elevation-default-layer-1)]";

export interface KanbanColumn<T> {
  /** Unique; an empty key is the "none" column (its test id ends in `-none`). */
  key: string;
  /** The column's accessible name. */
  label: string;
  /** What the header shows; the label in bold when absent. */
  header?: ReactNode;
  items: T[];
  /**
   * Every item of the column when the board holds one page of them (a server-paged list): the header
   * counts it, and a column holding fewer items than it draws `more` under its cards, never "empty".
   */
  total?: number;
  /** Drawn under the cards of a column cut short (`total` above its items): where to read the rest. */
  more?: ReactNode;
}

interface KanbanBoardProps<T> {
  columns: KanbanColumn<T>[];
  getId: (item: T) => string;
  renderCard: (item: T) => ReactNode;
  /** A card dropped on another column; absent: no card is draggable. */
  onMove?: (item: T, targetKey: string) => void;
  /** Whether this card may be dragged (default: every card, with `onMove`). */
  canDrag?: (item: T) => boolean;
  /** Shown in an empty column. */
  emptyLabel: string;
  /** The board's test id; each column's is `${testId}-${key || "none"}`. */
  testId: string;
  /** Each card's test id. */
  cardTestId: string;
  /** Extra attributes of each card (`data-*`). */
  cardAttributes?: (item: T) => Record<string, string>;
  /** Extra attributes of the board (`data-*`). */
  boardAttributes?: Record<string, string>;
  /** The column width class (default `w-72`). */
  columnClassName?: string;
}

export function KanbanBoard<T>({
  columns,
  getId,
  renderCard,
  onMove,
  canDrag,
  emptyLabel,
  testId,
  cardTestId,
  cardAttributes,
  boardAttributes,
  columnClassName = "w-72",
}: KanbanBoardProps<T>) {
  const { intl } = useFormatter();
  const [over, setOver] = useState<string | null>(null);
  const dragType = `application/x-kanban-${testId}`;
  const draggable = (item: T) => !!onMove && (canDrag ? canDrag(item) : true);

  const drop = (target: string) => (event: DragEvent<HTMLElement>) => {
    event.preventDefault();
    setOver(null);
    const id = event.dataTransfer.getData(dragType);
    for (const column of columns) {
      const item = column.items.find((i) => getId(i) === id);
      if (item !== undefined) {
        if (column.key !== target) onMove?.(item, target);
        return;
      }
    }
  };

  return (
    <div className="overflow-x-auto pb-2" data-testid={testId} {...boardAttributes}>
      <div className="flex min-w-max gap-3">
        {columns.map((column) => {
          const key = column.key;
          const total = Math.max(column.total ?? column.items.length, column.items.length);
          const cut = total > column.items.length;
          return (
            <section
              key={key || "none"}
              aria-label={column.label}
              data-testid={`${testId}-${key || "none"}`}
              onDragOver={onMove ? (event) => { event.preventDefault(); setOver(key); } : undefined}
              onDragLeave={onMove ? () => setOver((current) => (current === key ? null : current)) : undefined}
              onDrop={onMove ? drop(key) : undefined}
              className={cn(
                "flex shrink-0 flex-col gap-2 rounded-sm border border-elevation-subtle p-2.5",
                columnClassName,
                KANBAN_COLUMN_SURFACE,
                over === key && "ring-2 ring-focus",
              )}
            >
              <header className="flex items-center justify-between gap-2">
                {column.header ?? <span className="content-base font-semibold">{column.label}</span>}
                {/* Compact from 1,000 ("1.3K"), the exact count on hover, as the toolbar total (UX r2 B1 on #6147). */}
                <CompactFigure exact={exactCount(intl.locale, total)} srExact className="content-base font-semibold" testId={`${testId}-${key || "none"}-count`}>
                  {formatCount(intl.locale, total)}
                </CompactFigure>
              </header>
              {column.items.length === 0 ? (
                !cut && <p className="py-4 text-center content-caption text-default-secondary">{emptyLabel}</p>
              ) : (
                <ul className="flex flex-col gap-2">
                  {column.items.map((item) => {
                    const id = getId(item);
                    const canMove = draggable(item);
                    return (
                      <li
                        key={id}
                        draggable={canMove}
                        onDragStart={(event) => {
                          event.dataTransfer.setData(dragType, id);
                          event.dataTransfer.effectAllowed = "move";
                        }}
                        data-testid={cardTestId}
                        {...cardAttributes?.(item)}
                        className={cn(
                          "rounded-sm border border-elevation-subtle bg-elevation-default",
                          canMove && "cursor-grab active:cursor-grabbing",
                        )}
                      >
                        {renderCard(item)}
                      </li>
                    );
                  })}
                </ul>
              )}
              {cut && column.more}
            </section>
          );
        })}
      </div>
    </div>
  );
}
