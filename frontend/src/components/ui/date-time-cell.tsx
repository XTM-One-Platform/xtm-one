// SPDX-License-Identifier: Apache-2.0

import { UserTime } from "@/components/ui/user-time";
import { useFormatter } from "@/i18n";
import { formatTimeAgo } from "@/lib/relative-time";

/**
 * A date in a table row: the absolute date on the row ("Nov 7, 11:52 AM", "11月7日 11:52")
 * in the viewer's time zone, drawn in the accent color when that zone moved it from UTC
 * (`UserTime`), and the relative time ("2 hours ago", "2 時間前") with the stored UTC
 * instant in the shared tooltip, all in the app language. The row stays on one line; the
 * tooltip opens on hover and on keyboard focus. An empty value reads "-". In a row that
 * opens on its own the row is the only tab stop, so the date is not focusable there
 * (#12070, D2 of the #12074 retest).
 */
export function DateTimeCell({ value, testId }: { value: string | null | undefined; testId?: string }) {
  const { intl } = useFormatter();
  if (!value) return <span>-</span>;
  return <UserTime value={value} hint={formatTimeAgo(intl, value)} testId={testId} />;
}
