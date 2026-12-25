// SPDX-License-Identifier: Apache-2.0

/**
 * One entry of the notification bell. The entry is a button, so the keyboard
 * opens it, and its title and summary are one line each through
 * `TruncatedText`: a cut one is read whole in the tooltip, on hover and on
 * focus (#6658). A summary longer than a tooltip holds (`capTipText`) expands
 * inside the row instead. "Show more" and "Mark as read" are the button's
 * siblings, never nested in it, and neither opens the entry.
 */
import { useId, useRef, useState, type ReactNode } from "react";
import { Icon, IconButton } from "@filigran/design-system";

import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { isWaitingDecision, notificationSubtitle } from "@/lib/notification-kinds";
import { formatTimeAgo } from "@/lib/relative-time";
import { capTipText } from "@/lib/tip-text";
import { cn } from "@/lib/utils";
import type { NotificationItem } from "@/types";

export function NotificationBellRow({
  item,
  icon,
  onOpen,
  onMarkRead,
}: {
  item: NotificationItem;
  /** The glyph of the entry's kind. */
  icon: ReactNode;
  onOpen: () => void;
  onMarkRead: () => void;
}) {
  const { t_i18n, intl } = useFormatter();
  // Pinned until answered: the warning chrome, no read dot, no
  // "Mark as read"; opening it does not read it (#991).
  const isPinned = isWaitingDecision(item) && item.unread;
  const unread = isPinned || item.unread;
  const canMarkRead = unread && !isPinned;
  const entryRef = useRef<HTMLButtonElement>(null);
  const [expanded, setExpanded] = useState(false);
  const summaryId = useId();
  // Longer than a tooltip may hold (reminders, sign-in failures): read in the row.
  const expandable = item.summary != null && capTipText(item.summary) !== item.summary;
  const summaryTone = isPinned ? "text-feedback-warning-primary" : "text-default-secondary";
  return (
    <div
      className={cn(
        "relative group border-b border-elevation-subtle-soft last:border-0 hover:bg-elevation-hover transition-colors",
        isPinned ? "bg-feedback-warning-primary/[0.05] border-l-2 border-l-feedback-warning-primary/50" : unread && "bg-accent/[0.03]",
      )}
    >
      <button
        ref={entryRef}
        type="button"
        // An expandable entry ends above the text that follows it, so its focus ring crosses none.
        className={cn(
          "block w-full px-4 text-left rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-focus",
          expandable ? "pt-3 pb-1" : "py-3",
        )}
        onClick={onOpen}
      >
        <span className="flex items-center justify-between gap-2">
          <span className="flex items-center gap-1.5 min-w-0">
            {canMarkRead && <span className="flex h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />}
            {icon}
            <TruncatedText
              text={item.title}
              className={cn("content-compact", isPinned ? "font-semibold text-feedback-warning-primary" : unread ? "font-semibold" : "font-medium text-default-secondary")}
            />
          </span>
          <span className={cn("flex items-center gap-1 shrink-0", canMarkRead && "group-hover:mr-7 group-focus-within:mr-7")}>
            {isPinned && <span className="content-caption font-medium text-feedback-warning-primary mr-1">{t_i18n("Action needed")}</span>}
            <span className="content-caption text-default-secondary">{formatTimeAgo(intl, item.created_at)}</span>
          </span>
        </span>
        <span className="block content-caption text-default-secondary mt-0.5">{notificationSubtitle(item, t_i18n)}</span>
        {item.summary && !expanded && (
          <TruncatedText text={item.summary} className={cn("content-caption mt-0.5", summaryTone)} />
        )}
      </button>
      {expandable && (
        <div className="px-4 pb-2">
          {expanded && (
            <p id={summaryId} className={cn("content-caption whitespace-pre-line break-words", summaryTone)}>
              {item.summary}
            </p>
          )}
          <button
            type="button"
            aria-expanded={expanded}
            aria-controls={expanded ? summaryId : undefined}
            className="min-h-6 content-caption text-accent hover:underline rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
            onClick={() => setExpanded(!expanded)}
          >
            {expanded ? t_i18n("Show less") : t_i18n("Show more")}
          </button>
        </div>
      )}
      {canMarkRead && (
        <Tip content={t_i18n("Mark as read")}>
          {/* Always in the tab order, drawn on hover and on focus; no pointer target while it is not drawn. */}
          <IconButton
            type="button"
            variant="default"
            priority="tertiary"
            size="sm"
            aria-label={t_i18n("Mark as read")}
            className="absolute right-3 top-2.5 opacity-0 pointer-events-none group-hover:opacity-100 group-hover:pointer-events-auto group-focus-within:opacity-100 group-focus-within:pointer-events-auto"
            onClick={(event) => {
              // This button goes with the unread state: a keyboard user keeps their place on the entry.
              if (event.detail === 0) entryRef.current?.focus();
              onMarkRead();
            }}
            icon={<Icon name="check" size={16} aria-hidden />}
          />
        </Tip>
      )}
    </div>
  );
}
