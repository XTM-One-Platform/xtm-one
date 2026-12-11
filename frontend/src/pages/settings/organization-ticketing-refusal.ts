// SPDX-License-Identifier: Apache-2.0

/**
 * The save refusal of the ticketing project (#2887 UX B1): the organization profile PUT answers 422 with
 * `detail: {field: "ticketing.project", code, project, message}` (backend ctem_ticketing.target_problem).
 * The form draws it on the Ticketing project field in the reader's language, by its code, never the
 * backend English, the field path or the Jira permission names.
 */
import type { useFormatter } from "@/i18n";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

export interface TicketingRefusal {
  code: string;
  project: string;
}

/** The ticketing project refusal an API error carries, or `null` for any other error. */
export function ticketingRefusalOf(error: unknown): TicketingRefusal | null {
  const detail = (error as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return null;
  const { field, code, project } = detail as { field?: unknown; code?: unknown; project?: unknown };
  if (field !== "ticketing.project") return null;
  return { code: typeof code === "string" ? code : "", project: typeof project === "string" ? project : "" };
}

/**
 * A save refusal of the CTEM case sync's Jira field map or assignee (#4899): `detail.field` is
 * `ticketing.sync.field_map.<field id>[.<severity>]` or `ticketing.sync.assignee` (backend
 * ctem_ticketing._jira_field_problem). Drawn on that control, by its code, in the reader's language.
 */
export interface TicketingSyncRefusal {
  code: string;
  /** "field_map" or "assignee". */
  setting: "field_map" | "assignee";
  /** The Jira custom field id of a field_map refusal, "" for the assignee. */
  fieldId: string;
  /** The case severity of a value refusal (P1, P2, P3), "" when the field itself is refused. */
  severity: string;
}

/** The field map or assignee refusal an API error carries, or `null` for any other error. */
export function ticketingSyncRefusalOf(error: unknown): TicketingSyncRefusal | null {
  const detail = (error as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return null;
  const { field, code } = detail as { field?: unknown; code?: unknown };
  if (typeof field !== "string") return null;
  const kind = typeof code === "string" ? code : "";
  if (field === "ticketing.sync.assignee") return { code: kind, setting: "assignee", fieldId: "", severity: "" };
  const prefix = "ticketing.sync.field_map.";
  if (!field.startsWith(prefix)) return null;
  const [fieldId = "", severity = ""] = field.slice(prefix.length).split(".");
  return { code: kind, setting: "field_map", fieldId, severity };
}

/** The sentence under the refused field map or assignee control: what is wrong and what to do. */
export function ticketingSyncRefusalText(refusal: TicketingSyncRefusal, t_i18n: Translate): string {
  if (refusal.setting === "assignee") {
    return t_i18n("This account cannot be assigned issues of the project. Pick a user from the list.");
  }
  if (refusal.severity) return t_i18n("The Jira field does not offer this value. Pick one of the values listed.");
  return t_i18n("The project's create screen has no such field. Pick one of the fields listed.");
}

/**
 * Why the CTEM case sync card could not read the project's fields or users, with its fix (#4899, UX r1 B2 of
 * #4918): by the `reason_code` the sync-options route answers, never a generic "could not be read".
 * `integrations`: the fix is in Integrations, so the card links there. `null`: everything was read.
 */
export function ticketingSyncUnreadCause(
  data: { reason_code?: string | null } | undefined,
  failed: boolean,
  t_i18n: Translate,
): { text: string; integrations: boolean } | null {
  const code = failed ? "unread" : data?.reason_code;
  if (!code) return null;
  if (code === "not_authorized") {
    return { text: t_i18n("The Jira integration is not authorized: authorize it in Integrations."), integrations: true };
  }
  if (code === "no_site") {
    return { text: t_i18n("The Jira integration has no site or token: connect it again in Integrations."), integrations: true };
  }
  if (code === "integration_missing") {
    return { text: t_i18n("The ticketing integration no longer exists: pick another integration above."), integrations: false };
  }
  return {
    text: t_i18n("Jira did not return the project's fields or users. Check that the project exists and the integration can read it, then retry."),
    integrations: false,
  };
}

/** The sentence under the Ticketing project field: what is wrong and what to do, in the reader's language. */
export function ticketingRefusalText(refusal: TicketingRefusal, t_i18n: Translate): string {
  if (refusal.code === "grant_jira_create_permission") {
    return t_i18n("The integration's account cannot create issues in {project}. Give it that permission in Jira, or pick another project.", {
      project: refusal.project,
    });
  }
  return t_i18n("{project} does not exist or cannot be read with the integration's account. Pick another project.", { project: refusal.project });
}
