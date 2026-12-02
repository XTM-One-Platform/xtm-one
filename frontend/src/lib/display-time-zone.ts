// SPDX-License-Identifier: Apache-2.0

/**
 * The time zone every time on the platform is shown in.
 *
 * Timestamps travel as UTC (ISO 8601); the UI shows them in the viewer's zone:
 * the one set in their profile (`user.timezone`) when it is a real IANA zone,
 * else the browser's. `AppIntlProvider` sets it once `/auth/me` answers
 * (`setDisplayTimeZone`) and hands it to react-intl, so `intl.formatDate` and
 * the `lib/utils` formatters read the same zone. `UserTime` marks a time that
 * the zone moved away from UTC and shows the UTC instant in its tooltip.
 */

function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

/** True when *timeZone* is a zone `Intl` knows. */
function isValidTimeZone(timeZone: string | null | undefined): timeZone is string {
  if (!timeZone) return false;
  try {
    new Intl.DateTimeFormat("en-US", { timeZone });
    return true;
  } catch {
    return false;
  }
}

/** The zone times are shown in: the profile's when it is a real zone, else the browser's. */
export function viewerTimeZone(profileZone?: string | null): string {
  return isValidTimeZone(profileZone) ? profileZone : browserTimeZone();
}

const UTC_ZONES = new Set(["UTC", "Etc/UTC", "Etc/UCT", "UCT", "Etc/GMT", "GMT", "Etc/Universal", "Universal", "Etc/Zulu", "Zulu"]);

/** True when *timeZone* is UTC under one of its names: a time shown in it and
 *  again in UTC would read the same twice. */
export function isUtcZone(timeZone: string): boolean {
  return UTC_ZONES.has(timeZone);
}

let profileZone: string | null = null;

/** Record the signed-in user's profile zone (`null` signed out or unset). */
export function setDisplayTimeZone(zone: string | null | undefined): void {
  profileZone = isValidTimeZone(zone) ? zone : null;
}

/** The zone the platform shows times in right now. */
export function displayTimeZone(): string {
  return profileZone ?? browserTimeZone();
}

/** True when the zone comes from the user's profile, not the browser. */
export function displayTimeZoneFromProfile(): boolean {
  return profileZone !== null;
}

/** Minutes *timeZone* is ahead of UTC at the instant *at* (Paris in winter: 60). */
export function zoneOffsetMinutes(at: number, timeZone: string): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).formatToParts(at);
  const n = (type: Intl.DateTimeFormatPartTypes) => Number(parts.find((p) => p.type === type)?.value ?? 0);
  const asUtc = Date.UTC(n("year"), n("month") - 1, n("day"), n("hour") % 24, n("minute"), n("second"));
  return Math.round((asUtc - Math.floor(at / 1000) * 1000) / 60000);
}

/** `UTC+01:00`, `UTC-03:30`, `UTC` for an offset in minutes. */
export function formatUtcOffset(minutes: number): string {
  if (minutes === 0) return "UTC";
  const sign = minutes > 0 ? "+" : "-";
  const abs = Math.abs(minutes);
  return `UTC${sign}${String(Math.floor(abs / 60)).padStart(2, "0")}:${String(abs % 60).padStart(2, "0")}`;
}

/** The instant as stored, `2026-12-02 02:30:15 UTC`: the same in every language and zone. */
export function formatUtcInstant(at: number): string {
  return `${new Date(at).toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

/** Epoch milliseconds of an ISO string, a Date or a number; `null` when it is not a date. */
export function toInstant(value: string | number | Date | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  const at = typeof value === "number" ? value : typeof value === "string" ? Date.parse(value) : value.getTime();
  return Number.isFinite(at) ? at : null;
}
