// SPDX-License-Identifier: Apache-2.0

/**
 * A text of a page header, two lines at most (#10215), or one from 1440 px with `oneLineWide` (a header
 * whose facts already wrap there, #7377): the toggle shows only when the clamp cuts the
 * text, or when `full` holds more than `children`, and opens it in place (nothing lost).
 *
 * Clamped, the toggle sits on the last line only (one line tall, `1lh`), over its end on the page
 * background, with a fade into it so the cut word dissolves instead of being shaved; it adds no row and
 * never covers line one (UX round 2 B1). With `full` it sits beside the text instead, so it covers
 * nothing of a text that fits. Expanded, the paragraph turns inline and the toggle follows its last
 * word. Its hit area is 24 px tall in every state, from a transparent `::before`, not from the visible box.
 *
 * One button instance stays mounted in both states, at the same place in the tree, so activating it
 * never drops the keyboard focus (UX round 2 B2).
 */
import { useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";

import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";

export function ClampedText({
  children,
  full,
  type = "content-compact",
  role,
  oneLineWide = false,
  className,
  textClassName,
  testId,
}: {
  children: ReactNode;
  /** The whole text, when `children` is a shortened reading of it: what the toggle opens. */
  full?: ReactNode;
  /** The type token of the text and of its toggle. */
  type?: "content-compact" | "content-caption";
  /** The role of the text alone, so a live region never reads the toggle. */
  role?: "status";
  /** One line instead of two from 1440 px, the width the header height budget is set at. */
  oneLineWide?: boolean;
  className?: string;
  textClassName?: string;
  testId: string;
}) {
  const { t_i18n } = useFormatter();
  const id = useId();
  const ref = useRef<HTMLParagraphElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);
  const shortened = full !== undefined;

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || expanded) return;
    const measure = () => setOverflows(el.scrollHeight > el.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [children, expanded]);

  const placement = expanded ? "inline" : shortened ? "beside" : "line-end";
  return (
    <div className={cn("relative", type, placement === "beside" && "flex items-end gap-1", className)} data-testid={testId}>
      <p
        id={id}
        ref={ref}
        role={role}
        className={cn(type, "min-w-0 break-words", textClassName, expanded ? "inline" : "line-clamp-2", !expanded && oneLineWide && "min-[1440px]:line-clamp-1")}
        data-clamped={expanded ? "false" : "true"}
      >
        {expanded && shortened ? full : children}
      </p>
      {(overflows || expanded || shortened) && (
        <button
          type="button"
          className={cn(
            type,
            "inline-flex h-[1lh] items-center rounded-sm font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus",
            // The 24 px hit area: transparent, centred on the one-line box.
            "before:absolute before:inset-x-0 before:top-1/2 before:h-6 before:-translate-y-1/2 before:content-['']",
            placement === "inline" && "relative ml-1 align-baseline",
            placement === "beside" && "relative shrink-0",
            placement === "line-end" && "absolute bottom-0 right-0 bg-elevation-default pl-1",
          )}
          data-placement={placement}
          data-box="one-line"
          aria-expanded={expanded}
          aria-controls={id}
          onClick={() => setExpanded((v) => !v)}
        >
          {placement === "line-end" && (
            <span
              aria-hidden
              data-testid={`${testId}-fade`}
              className="pointer-events-none absolute inset-y-0 right-full w-8 bg-gradient-to-r from-transparent to-[var(--bg-elevation-default)]"
            />
          )}
          {expanded ? t_i18n("Show less") : t_i18n("Read more")}
        </button>
      )}
    </div>
  );
}
