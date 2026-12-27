// SPDX-License-Identifier: Apache-2.0
/**
 * The dismissible context notices (#11586): no permanent, non-dismissible
 * block on the command center. What a person closed is
 * stored on the user (`users.organization_context_notice_dismissed`), never
 * in localStorage, so it holds across reloads, browsers and devices:
 *
 * - the organization context fields the context notice asked for when they
 *   closed it (contract paths; the home, a stage page and the briefing share
 *   the list): it comes back only for a field outside that list;
 * - `generic:<notice id>` for a widget's "this is generic" qualifier closed.
 */
import { useCallback, useMemo } from "react";

import { useUpdateProfile } from "@/hooks/api/useAuthApi";
import { useAuth } from "@/hooks/useAuth";

export const GENERIC_NOTICE_PREFIX = "generic:";

/** Whether the context notice shows: some field it asks for was not asked for when it was closed. */
export function contextNoticeVisible(missing: readonly string[], dismissed: readonly string[] | null | undefined): boolean {
  if (dismissed == null) return true;
  const closed = new Set(dismissed);
  return missing.some((field) => !closed.has(field));
}

/** The next stored list once *keys* are closed: what was closed before, plus *keys*, deduplicated. */
export function withDismissed(dismissed: readonly string[] | null | undefined, keys: readonly string[]): string[] {
  return [...new Set([...(dismissed ?? []), ...keys])];
}

export function useNoticeDismissals() {
  const { user } = useAuth();
  const updateProfile = useUpdateProfile();
  const dismissed = user?.organization_context_notice_dismissed ?? null;
  const dismiss = useCallback(
    (keys: readonly string[]) =>
      // Whole-field write; `useUpdateProfile` patches `["me"]` optimistically,
      // so the notice goes at once and comes back if the round-trip fails.
      updateProfile.mutate({ organization_context_notice_dismissed: withDismissed(dismissed, keys) }),
    [updateProfile, dismissed],
  );
  return useMemo(() => ({ dismissed, dismiss }), [dismissed, dismiss]);
}
