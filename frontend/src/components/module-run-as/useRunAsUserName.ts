// SPDX-License-Identifier: Apache-2.0

import { useUserDirectoryByIds } from "@/hooks/api/useAuthApi";
import { useFormatter } from "@/i18n";

/**
 * The name a background pass reads a module as (#2739): the user's name, else the email; `owner` adds
 * "(integration owner)" when the pass falls back to the integration's owner. `ownerName` is the integration's
 * own `owner_name`, read first. The one id is resolved through the person directory (`GET /users/directory?ids=`,
 * every signed-in person), never the administrators' user list: a CTEM viewer reading the Exposure policy got a
 * 403 there and the section crashed (#5130).
 */
export function useRunAsUserName(userId: string | null, { owner = false, ownerName }: { owner?: boolean; ownerName?: string | null } = {}): string {
  const { t_i18n } = useFormatter();
  const lookup = Boolean(userId) && !(owner && ownerName?.trim());
  const { data: people } = useUserDirectoryByIds(lookup && userId ? [userId] : null);
  if (!userId) return t_i18n("Not set");
  const person = people?.find((p) => p.id === userId);
  const name = (owner && ownerName?.trim()) || person?.full_name?.trim() || person?.email || t_i18n("A specific user");
  return owner ? t_i18n("{name} (integration owner)", { name }) : name;
}
