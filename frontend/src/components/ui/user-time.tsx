// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from "react";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import {
  displayTimeZone,
  displayTimeZoneFromProfile,
  formatUtcInstant,
  formatUtcOffset,
  toInstant,
  zoneOffsetMinutes,
} from "@/lib/display-time-zone";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";

/**
 * What the tooltip of a shown time says: the instant as stored (UTC) and the
 * zone it was converted to, with where that zone comes from. `null` for a
 * value that is not a date.
 */
function useUserTimeDetails(value: string | number | Date | null | undefined): {
  shifted: boolean;
  lines: string[];
} | null {
  const { t_i18n } = useFormatter();
  const at = toInstant(value);
  if (at === null) return null;
  const zone = displayTimeZone();
  const offset = formatUtcOffset(zoneOffsetMinutes(at, zone));
  const shifted = offset !== "UTC";
  const zoneName = zone.replace(/_/g, " ");
  return {
    shifted,
    lines: [
      t_i18n("UTC time: {time}", { time: formatUtcInstant(at) }),
      displayTimeZoneFromProfile()
        ? t_i18n("Shown in {zone} ({offset}), the time zone of your profile", { zone: zoneName, offset })
        : t_i18n("Shown in {zone} ({offset}), your browser's time zone: set yours in your profile", { zone: zoneName, offset }),
    ],
  };
}

interface UserTimeProps {
  /** The instant (ISO 8601 string, epoch milliseconds or Date). Empty reads "-". */
  value: string | number | Date | null | undefined;
  /** The text shown; the compact date and time in the app language by default. */
  children?: ReactNode;
  /** A first tooltip line, above the UTC instant (e.g. "2 hours ago"). */
  hint?: ReactNode;
  className?: string;
  /** A tab stop by default, none inside a routed row (`useTriggerTabIndex`); -1 inside a button. */
  tabIndex?: number;
  testId?: string;
}

/**
 * A time as the viewer reads it: in the zone of their profile (else their
 * browser's, `lib/display-time-zone.ts`). When that zone moves it away from
 * UTC it is drawn in the accent color with a dotted underline, so a
 * converted time is never taken for the stored one, and the tooltip (hover
 * and keyboard focus) gives the real UTC timestamp and the zone used.
 */
export function UserTime({ value, children, hint, className, tabIndex, testId }: UserTimeProps) {
  const { intl } = useFormatter();
  const triggerTabIndex = useTriggerTabIndex();
  const details = useUserTimeDetails(value);
  if (!details) return <span data-testid={testId}>{value ? String(value) : "-"}</span>;
  const text = children ?? formatShortDateTimeIntl(intl, new Date(toInstant(value) as number));
  return (
    <Tip
      content={
        <span className="flex flex-col gap-0.5">
          {hint ? <span>{hint}</span> : null}
          {details.lines.map((line) => (
            <span key={line}>{line}</span>
          ))}
        </span>
      }
    >
      <span
        tabIndex={tabIndex ?? triggerTabIndex}
        data-testid={testId}
        data-time-shifted={details.shifted ? "true" : undefined}
        className={cn(
          "whitespace-nowrap rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-focus",
          details.shifted && "text-accent underline decoration-dotted underline-offset-2",
          className,
        )}
      >
        {text}
      </span>
    </Tip>
  );
}
