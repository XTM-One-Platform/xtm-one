// SPDX-License-Identifier: Apache-2.0

/**
 * One compact figure in the reader's locale, the exact value on hover
 * (#10476). The text comes from `useNumberFormat` (hooks/useNumberFormat);
 * the exact form is the `title`, only when it differs from the text drawn, so
 * "921" carries no tooltip.
 *
 * `srExact` (#5272) is for a figure inside a control's accessible name (a
 * segment, a tab): the compact text is hidden from assistive technology and
 * the exact value is read instead, so the name says "All 99,816", not
 * "All 99.8K". It applies only when the two texts differ. The figure and its
 * `sr-only` text share one positioned box (`relative`), so the absolutely
 * positioned screen-reader text stays inside its caller's scroll clip and never
 * widens the page (UX r3 B1 on #6147: a Kanban header scrolled the page sideways).
 */
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

interface CompactFigureProps {
  /** The compact text drawn. */
  children: ReactNode;
  /** The exact text, shown on hover when it differs from the compact one. */
  exact: string;
  className?: string;
  testId?: string;
  /** Read the exact value, not the compact text, in the accessible name. */
  srExact?: boolean;
  /** Mark the drawn figure as a count slot (`data-count-slot`), for the callers that measure it. */
  countSlot?: boolean;
}

/** One compact figure, its exact value in `title`. Never wraps. */
export function CompactFigure({ children, exact, className, testId, srExact = false, countSlot = false }: CompactFigureProps) {
  const same = typeof children === "string" && children === exact;
  const title = same ? undefined : exact;
  const figure = (
    <span
      className={cn("whitespace-nowrap tabular-nums", className)}
      title={title}
      data-testid={testId}
      data-count-slot={countSlot ? "true" : undefined}
      aria-hidden={srExact && !same ? true : undefined}
    >
      {children}
    </span>
  );
  if (!srExact || same) return figure;
  return (
    <span className="relative inline-flex">
      {figure}
      <span className="sr-only">{exact}</span>
    </span>
  );
}
