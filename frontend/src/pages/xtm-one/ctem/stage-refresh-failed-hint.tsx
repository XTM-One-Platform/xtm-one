// SPDX-License-Identifier: Apache-2.0

/**
 * Why the stage assessment shown is not the newest run's (#5518): a newer
 * refresh hit an integration 401 or 403 and could not assess the stage, so the
 * backend keeps the earlier assessment and answers `refresh_failed`. A 403 on
 * an action is a permission the member's account lacks (ask an administrator);
 * a 401 is no usable account (sign in once). One implementation for the command
 * center stage card (compact) and the stage page (full).
 */
import { Icon } from "@filigran/design-system";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO } from "@/lib/constants";
import { formatList } from "@/lib/format-list";
import { cn } from "@/lib/utils";
import type { CtemStageRefreshFailed } from "@/types";

export type RefreshFailedKind = "permission" | "sign_in";

/** The kind of the failure and the modules it names. A rejected credential
 *  (401) on any module outranks a missing permission (403): signing in comes
 *  first. Unknown statuses read as sign in. */
export function refreshFailedKind(hint: CtemStageRefreshFailed): { kind: RefreshFailedKind; modules: string[] } {
  const failures = hint.integration_auth_failures ?? [];
  const rejected = failures.filter((f) => String(f.status) !== "403");
  const chosen = rejected.length > 0 ? rejected : failures;
  const modules = Array.from(new Set(chosen.map((f) => f.integration).filter((m): m is string => !!m)));
  return { kind: rejected.length > 0 || failures.length === 0 ? "sign_in" : "permission", modules };
}

export function StageRefreshFailedHint({
  hint,
  compact = false,
  className,
}: {
  hint: CtemStageRefreshFailed;
  /** The stage card strip: a shorter sentence on two lines at most. */
  compact?: boolean;
  className?: string;
}) {
  const { t_i18n, locale } = useFormatter();
  const { kind, modules } = refreshFailedKind(hint);
  // The backend names the integration on every failure; both modules when not.
  const named = modules.length > 0 ? modules : ["opencti", "openaev"];
  const names = formatList(named.map((m) => CTEM_PRODUCT_INFO[m]?.name ?? m), locale);
  let text: string;
  if (compact) {
    text = kind === "permission"
      ? t_i18n("Last refresh failed: your account lacks a permission in {modules}. Ask an administrator.", { modules: names })
      : t_i18n("Last refresh failed: sign in to {modules} once, then regenerate.", { modules: names });
  } else {
    text = kind === "permission"
      ? t_i18n("The last refresh could not assess this stage: your account lacks a permission in {modules}. Ask an administrator. Showing the previous assessment.", { modules: names })
      : t_i18n("The last refresh could not assess this stage: sign in to {modules} once, then regenerate. Showing the previous assessment.", { modules: names });
  }
  return (
    <p
      className={cn("flex items-start gap-1 text-default-secondary", compact ? "content-caption" : "content-compact", className)}
      data-testid="ctem-stage-refresh-failed"
      data-kind={kind}
    >
      <Icon name="triangle-alert" size={16} className={cn("shrink-0 text-feedback-warning-tertiary", !compact && "mt-0.5")} aria-hidden />
      <span className={cn(compact && "line-clamp-2")}>{text}</span>
    </p>
  );
}
