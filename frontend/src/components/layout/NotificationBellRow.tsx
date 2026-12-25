// SPDX-License-Identifier: Apache-2.0

/**
 * One entry of the notification bell. The entry is a button, so the keyboard
 * opens it, and its title and summary are one line each through
 * `TruncatedText`: a cut one is read whole in the tooltip, on hover and on
 * focus (#6658). "Mark as read" is the button's sibling, never nested in it,
 * and shows on hover or while the entry holds the focus.
 */
import type { ReactNode } from "react";
import { Icon } from "@filigran/design-system";

import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { isWaitingDecision, notificationSubtitle } from "@/lib/notification-kinds";
import { formatTimeAgo } from "@/lib/relative-time";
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
  return (
    <div
      className={cn(
        "relative group border-b border-elevation-subtle-soft last:border-0 hover:bg-elevation-hover transition-colors",
        isPinned ? "bg-feedback-warning-primary/[0.05] border-l-2 border-l-feedback-warning-primary/50" : unread && "bg-accent/[0.03]",
      )}
    >
      <button
        type="button"
        className="block w-full px-4 py-3 text-left rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-focus"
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
          <span className={cn("flex items-center gap-1 shrink-0", canMarkRead && "group-hover:mr-5 group-focus-within:mr-5")}>
            {isPinned && <span className="content-caption font-medium text-feedback-warning-primary mr-1">{t_i18n("Action needed")}</span>}
            <span className="content-caption text-default-secondary">{formatTimeAgo(intl, item.created_at)}</span>
          </span>
        </span>
        <span className="block content-caption text-default-secondary mt-0.5">{notificationSubtitle(item, t_i18n)}</span>
        {item.summary && (
          <TruncatedText
            text={item.summary}
            className={cn("content-caption mt-0.5", isPinned ? "text-feedback-warning-primary" : "text-default-secondary")}
          />
        )}
      </button>
      {canMarkRead && (
        <Tip content={t_i18n("Mark as read")}>
          <button
            type="button"
            aria-label={t_i18n("Mark as read")}
            className="absolute right-4 top-3.5 hidden h-4 w-4 items-center justify-center rounded-sm hover:bg-elevation-hover group-hover:flex group-focus-within:flex focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
            onClick={onMarkRead}
          >
            <Icon name="check" size={16} className="text-default-secondary" aria-hidden />
          </button>
        </Tip>
      )}
    </div>
  );
}
