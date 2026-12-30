// SPDX-License-Identifier: Apache-2.0

/** What a save says of the held signals it decides again (#7355, #7389). */

/** Past it the count of the signals to check again is not exact (the backend stops there, `COUNT_MAX`). */
const COUNTED_SIGNALS_MAX = 10_000;

/** What an uncounted recheck says. @i18n-keys */
const UNCOUNTED = {
  assets: "The signals on the watchlist for these assets will be checked again.",
  policy: "The signals on the watchlist for their criticality will be checked again.",
} as const;

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** The note under a save; empty when none is to be checked again, *count* null when they were not counted in time. */
export function recheckNote(count: number | null | undefined, t: Translate, figure: (count: number) => string, of: keyof typeof UNCOUNTED = "assets"): string {
  if (count === null) return t(UNCOUNTED[of]);
  if (!count) return "";
  if (count > COUNTED_SIGNALS_MAX) return t("More than {shown} signals on the watchlist will be checked again. Cases open a few at a time.", { shown: figure(COUNTED_SIGNALS_MAX) });
  return t("{count, plural, one {{shown} signal on the watchlist will be checked again.} other {{shown} signals on the watchlist will be checked again. Cases open a few at a time.}}", { count, shown: figure(count) });
}
