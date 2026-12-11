// SPDX-License-Identifier: Apache-2.0

/**
 * The shell of a Filigran Experience card, as OpenCTI draws it
 * (`settings/experience/ExperienceCard.tsx`, `ExperienceDetailRow.tsx`,
 * `ExperienceFeatureTile.tsx`) and OpenAEV's Filigran Experience screen: an
 * outlined surface with a 135deg accent wash, a framed icon box, an accent
 * overline above the title, label / value rows with a hairline between them,
 * feature tiles and a footer that hosts the actions.
 *
 * Local, not the design system's Card parts: the OpenCTI look (the wash, the
 * framed icon, the overline, the rows) is not theirs. It is built from the
 * `Card` surface and design-system tokens only (the accent is
 * `filigran-tonic-accent`, never a literal colour). Kept next to the XTM Hub
 * card until the Enterprise Edition card (#3598) needs it elsewhere.
 */

import { useId, type ReactNode } from "react";
import { Card } from "@/components/ui/card";
import { cn } from "@/lib/utils";

interface ExperienceCardProps {
  /** The glyph in the framed box (a decorative `<Icon>`). */
  icon: ReactNode;
  overline: string;
  /** The card's heading: an `h2`, with the page's `h1` above. */
  title: string;
  /** The actions, right-aligned under a hairline. */
  footer?: ReactNode;
  children: ReactNode;
  id?: string;
  "data-testid"?: string;
  /** Set while the body is being measured, so a screen reader waits for it. */
  busy?: boolean;
}

export function ExperienceCard({ icon, overline, title, footer, children, busy, ...rest }: ExperienceCardProps) {
  const titleId = useId();
  return (
    <Card
      role="region"
      aria-labelledby={titleId}
      aria-busy={busy || undefined}
      className="flex h-full min-w-0 flex-col gap-4 rounded-sm p-4 bg-linear-135 from-filigran-tonic-accent/8 to-transparent to-60%"
      {...rest}
    >
      <div className="flex items-center gap-4">
        <div className="flex size-13 shrink-0 items-center justify-center rounded-sm border border-filigran-tonic-accent/30 bg-filigran-tonic-accent/12 text-filigran-tonic-accent">
          {icon}
        </div>
        <div className="min-w-0 flex-1">
          <p className="font-sans-geologica content-compact font-semibold uppercase tracking-widest text-filigran-tonic-accent">
            {overline}
          </p>
          <h2 id={titleId} className="font-sans-geologica title-md text-default-primary">
            {title}
          </h2>
        </div>
      </div>
      <div className="flex min-w-0 grow flex-col gap-4">{children}</div>
      {footer && (
        <div className="flex flex-wrap items-center justify-end gap-2 border-t border-elevation-subtle-soft pt-4">
          {footer}
        </div>
      )}
    </Card>
  );
}

/** The pitch title under the card's heading. */
export function ExperienceHeadline({ children }: { children: ReactNode }) {
  return <p className="font-sans-geologica title-xs text-default-primary">{children}</p>;
}

/**
 * A label / value row of a card's `<dl>` (`ExperienceDetailList`): the label
 * (secondary ink) at the start, the value at the end, a hairline under it
 * unless it is the last. Wraps on a narrow screen; a long value is cut at the
 * end of the line, never pushed out of the card.
 */
export function ExperienceDetailRow({
  label,
  divider = true,
  children,
}: {
  label: ReactNode;
  divider?: boolean;
  /** The value; empty renders the label alone (no placeholder). */
  children?: ReactNode;
}) {
  return (
    <div
      className={cn(
        "flex flex-wrap items-center justify-between gap-x-4 gap-y-1 py-2.5",
        divider && "border-b border-elevation-subtle-soft",
      )}
    >
      <dt className="content-base text-default-secondary">{label}</dt>
      <dd className="min-w-0 max-w-full">{children}</dd>
    </div>
  );
}

/** The rows of a card, as one description list. */
export function ExperienceDetailList({ children }: { children: ReactNode }) {
  return <dl className="min-w-0">{children}</dl>;
}

/** An icon and a label: one capability the card showcases. */
export function ExperienceFeatureTile({ icon, label }: { icon: ReactNode; label: string }) {
  return (
    <li className="flex items-center gap-2 rounded-sm border border-elevation-subtle-soft p-2">
      <span className="flex size-7.5 shrink-0 items-center justify-center rounded-sm bg-filigran-tonic-accent/10 text-filigran-tonic-accent">
        {icon}
      </span>
      <span className="content-compact font-medium text-default-primary">{label}</span>
    </li>
  );
}

/** The grid the feature tiles sit in: as many 220 px columns as fit. */
export function ExperienceFeatureGrid({ children }: { children: ReactNode }) {
  return <ul className="grid grid-cols-[repeat(auto-fill,minmax(220px,1fr))] gap-3">{children}</ul>;
}
