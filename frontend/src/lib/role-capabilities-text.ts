// SPDX-License-Identifier: Apache-2.0

import { CAPABILITIES, CAPABILITY_LABELS } from "@/lib/capabilities";
import { formatList } from "@/lib/format-list";
import type { GroupRole } from "@/types";

/**
 * The capabilities a role carries, in the server's order, as one list in the
 * viewer's language ("a, b and c", "a、b"): never a literal ", " (#5157).
 */
export function roleCapabilitiesText(
  role: Pick<GroupRole, "capabilities">,
  t: (key: string) => string,
  locale: string,
): string {
  const held = CAPABILITIES.filter((c) => role.capabilities.includes(c));
  if (held.length === 0) return t("None");
  if (held.length === CAPABILITIES.length) return t("Every capability");
  return formatList(
    held.map((c) => t(CAPABILITY_LABELS[c])),
    locale,
  );
}
