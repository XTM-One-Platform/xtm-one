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

/** The sentence under the Ticketing project field: what is wrong and what to do, in the reader's language. */
export function ticketingRefusalText(refusal: TicketingRefusal, t_i18n: Translate): string {
  if (refusal.code === "grant_jira_create_permission") {
    return t_i18n("The integration's account cannot create issues in {project}. Give it that permission in Jira, or pick another project.", {
      project: refusal.project,
    });
  }
  return t_i18n("{project} does not exist or cannot be read with the integration's account. Pick another project.", { project: refusal.project });
}
