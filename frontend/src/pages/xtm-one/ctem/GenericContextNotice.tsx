// SPDX-License-Identifier: Apache-2.0

/**
 * The command center's honest-scope notice (#11213, #11324): a widget whose
 * content comes from module-wide figures or from data that ignores the
 * organization context says so, to every reader. An administrator also gets
 * the link that fills the first of the gaps behind it (#6843), when there is
 * one. Shared by Act now, the exposure briefing and Stats and coverage, so
 * every generic widget reads the same.
 *
 * Every one of them sits on the home command center, where no block is
 * permanent (#11586): the X closes it for this person (stored on the user as
 * `generic:<testId>`, every device); it stays closed while the widget is
 * generic.
 */
import { DashboardNotice, NoticeAction } from "@/components/ui/dashboard-notice";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import type { CtemContextState } from "@/types";

import { contextGaps, type ContextGapField } from "./context-gaps";
import { GENERIC_NOTICE_PREFIX, useNoticeDismissals } from "./notice-dismissal";

export interface GenericContextNoticeProps {
  /** The notice title, translated ("These actions are generic"). */
  title: string;
  /** What is generic, translated. */
  text: string;
  /** The posture's context, for the link. */
  context: CtemContextState | null | undefined;
  /** The only field that would tailor this widget; any gap of the context without it. */
  field?: ContextGapField;
  testId: string;
}

export function GenericContextNotice({ title, text, context, field, testId }: GenericContextNoticeProps) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const { dismissed, dismiss } = useNoticeDismissals();
  const key = `${GENERIC_NOTICE_PREFIX}${testId}`;
  if (dismissed?.includes(key)) return null;
  const gap = isAdmin ? contextGaps(context?.gaps, context).find((g) => field === undefined || g.field === field) : undefined;
  return (
    <DashboardNotice
      variant="info"
      title={title}
      onDismiss={() => dismiss([key])}
      actions={
        gap && (
          <NoticeAction variant="info" to={gap.href}>
            {t_i18n(gap.action)}
          </NoticeAction>
        )
      }
    >
      <span data-testid={testId}>{text}</span>
    </DashboardNotice>
  );
}
