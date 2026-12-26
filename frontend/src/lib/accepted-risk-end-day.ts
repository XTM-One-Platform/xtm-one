// SPDX-License-Identifier: Apache-2.0

import type { IntlShape } from "react-intl";

/**
 * The day an accepted risk ends, in the reader's language. An end stored as the end of a UTC day (an option or a
 * policy line that named a day) is that day everywhere: read in Paris it would be the next one.
 */
export function formatEndDay(intl: Pick<IntlShape, "formatDate">, iso: string): string {
  const utcDay = /T23:59:59(\.\d+)?(Z|\+00:00)$/.test(iso);
  return intl.formatDate(iso, { dateStyle: "medium", timeZone: utcDay ? "UTC" : undefined });
}
