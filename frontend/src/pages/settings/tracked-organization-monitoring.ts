// SPDX-License-Identifier: Apache-2.0

/**
 * The monitoring of a tracked organization in words (#7464): its state, what is missing, the error with its fix.
 * Pure, so the mapping is unit-tested. The reasons of an error are the signal sources' own.
 */
import type { MonitoringPreview, MonitoringResult, MonitoringStatus } from "@/hooks/api/useOrganizationsApi";
import { formatCount } from "@/lib/number-format";
import { sourceReasonLine } from "@/pages/xtm-one/ctem/loop/platform-sources";

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** @i18n-keys */
export const MONITORING_STATE_LABEL = {
  off: "Monitoring off",
  connected: "Connected",
  unavailable: "Not watched",
  error: "Error",
} as const satisfies Record<MonitoringStatus["state"], string>;

export const MONITORING_STATE_TONE = {
  off: "neutral",
  connected: "low",
  // On, yet nothing arrives: it asks for attention, unlike a monitoring that is off.
  unavailable: "medium",
  error: "critical",
} as const satisfies Record<MonitoringStatus["state"], "low" | "medium" | "critical" | "neutral">;

/** What is missing before an organization can be watched. @i18n-keys */
const REQUIREMENT_TEXT = {
  not_recorded: "This platform records no exposure event, so an organization cannot be watched from here.",
  opencti_not_connected: "OpenCTI is not connected.",
  source_off: "The OpenCTI live listener is off.",
  path_off: "Reports and incidents naming a tracked organization are set to not used.",
  not_linked: "It is not linked to an OpenCTI organization.",
  not_tracked: "It is no longer a tracked organization.",
} as const satisfies Record<NonNullable<MonitoringResult["refused"]>, string>;

/** The link to the page that fixes it, for the requirements met elsewhere. @i18n-keys */
export const REQUIREMENT_FIX_LABEL = {
  opencti_not_connected: "Connect OpenCTI",
  source_off: "Turn on the OpenCTI source",
  path_off: "Change this setting",
} as const;

export function requirementText(code: NonNullable<MonitoringResult["refused"]>, t_i18n: Translate): string {
  return t_i18n(REQUIREMENT_TEXT[code]);
}

/** Why a state is not `connected`, with its fix; empty when there is nothing to say. */
export function monitoringReason(status: MonitoringStatus, t_i18n: Translate): string {
  if (status.state === "unavailable" && status.blocked_by) return requirementText(status.blocked_by, t_i18n);
  if (status.state === "error") return sourceReasonLine(status, null, t_i18n);
  return "";
}

/** The volume of the last days in one sentence, its figures compact. */
export function previewText(preview: MonitoringPreview, locale: string, t_i18n: Translate): string {
  const text = t_i18n(
    "{reports, plural, =0 {No report} one {{shownReports} report} other {{shownReports} reports}} and {incidents, plural, =0 {no incident} one {{shownIncidents} incident} other {{shownIncidents} incidents}} named it in OpenCTI in the last {days, plural, one {# day} other {# days}}.",
    {
      reports: preview.reports,
      shownReports: formatCount(locale, preview.reports),
      incidents: preview.incidents,
      shownIncidents: formatCount(locale, preview.incidents),
      days: preview.window_days,
    },
  );
  return preview.capped ? `${text} ${t_i18n("There are more incidents than were counted.")}` : text;
}
