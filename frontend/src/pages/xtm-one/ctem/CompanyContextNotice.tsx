// SPDX-License-Identifier: Apache-2.0

/**
 * The organization context behind a CTEM page (#11464, #6843): the one notice
 * that asks for what the scores lack, on the home command center, a stage page
 * and the exposure briefing.
 *
 * - For administrators only: they are the ones who can fill it.
 * - It names real gaps only (`context-gaps.ts`): what is empty, what it changes
 *   and the link to the page that fills it. One gap is the title itself;
 *   several are one line each in one notice, never several banners. No gap, or
 *   a posture not read yet: nothing is drawn, so nothing flashes on load.
 * - A stage page passes the gaps of its stage, the other pages every gap.
 * - Dismissible (#11586, #5043): the close is stored per user server-side with
 *   the fields asked for then; it comes back only for a field outside them.
 *
 * A complete context is one quiet confirmation line (`ContextScoredLine`),
 * drawn by the page header itself (#12258), never on a row of its own.
 */
import { Icon, Link } from "@filigran/design-system";
import { Link as RouterLink } from "react-router-dom";

import { DashboardNotice, NoticeAction } from "@/components/ui/dashboard-notice";
import { IN_APP_LINK_CLASS } from "@/components/ui/in-app-link";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { CtemContextState } from "@/types";

import { contextGaps } from "./context-gaps";
import { contextNoticeVisible, useNoticeDismissals } from "./notice-dismissal";

/**
 * The quiet confirmation of a complete context. Default: one 32 px row line
 * (the dashboard toolbar, #12258). `inline`: caption text for a header line,
 * no fixed height so the line keeps its own, last to shrink with an ellipsis
 * and the whole sentence in its title when the line is short of room.
 */
export function ContextScoredLine({ className, inline = false }: { className?: string; inline?: boolean }) {
  const { t_i18n } = useFormatter();
  const sentence = t_i18n("Scored against your organization context.");
  if (inline) {
    return (
      <span
        className={cn("inline-flex min-w-0 shrink items-center gap-1.5 content-caption text-default-secondary", className)}
        data-testid="ctem-context-complete"
        title={sentence}
      >
        <Icon name="check" size={16} className="shrink-0 text-feedback-success-primary" aria-hidden />
        <span className="truncate">{sentence}</span>
      </span>
    );
  }
  return (
    <span
      className={cn("inline-flex h-8 items-center gap-1.5 content-compact text-default-secondary", className)}
      data-testid="ctem-context-complete"
    >
      <Icon name="check" size={16} className="text-feedback-success-primary" />
      {sentence}
    </span>
  );
}

export function CompanyContextNotice({
  context,
  fields = context?.gaps,
  className,
}: {
  context: CtemContextState | undefined;
  /** The gaps of one stage (`stage.context_gaps`); every gap of the context without it. */
  fields?: readonly string[];
  className?: string;
}) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const { dismissed, dismiss } = useNoticeDismissals();
  const gaps = contextGaps(fields, context);
  const asked = gaps.map((gap) => gap.field);
  if (!isAdmin || gaps.length === 0 || !contextNoticeVisible(asked, dismissed)) return null;

  const single = gaps.length === 1 ? gaps[0] : null;
  return (
    <DashboardNotice
      variant="info"
      className={className}
      title={single ? t_i18n(single.title) : t_i18n("Tailor the scores to your organization")}
      actions={
        single ? (
          <NoticeAction variant="info" to={single.href}>
            {t_i18n(single.action)}
          </NoticeAction>
        ) : undefined
      }
      onDismiss={() => dismiss(asked)}
      dismissLabel={t_i18n("Dismiss until something else is missing")}
    >
      {single ? (
        <span data-testid="ctem-context-gaps">{t_i18n(single.effect)}</span>
      ) : (
        <ul className="flex flex-col gap-1" data-testid="ctem-context-gaps">
          {gaps.map((gap) => (
            <li key={gap.field} data-testid={`ctem-context-gap-${gap.field}`}>
              <span className="font-medium text-default-primary">{t_i18n("{sentence}.", { sentence: t_i18n(gap.title) })}</span> {t_i18n(gap.effect)}{" "}
              <Link asChild size="compact" className={cn(IN_APP_LINK_CLASS, "whitespace-nowrap")}>
                <RouterLink to={gap.href}>{t_i18n(gap.action)}</RouterLink>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </DashboardNotice>
  );
}
