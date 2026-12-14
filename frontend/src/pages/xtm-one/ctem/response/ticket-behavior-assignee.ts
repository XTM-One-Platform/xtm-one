// SPDX-License-Identifier: Apache-2.0

/**
 * The default assignee of a ticket behaviour as a person reads it (#5394): the stored value is the provider's
 * account id (a Jira accountId, a GitHub login), never shown raw. The list answers `assignee_name`, read through
 * the integration: a name, "Unknown user" with the id in a tooltip when the integration did not resolve it (user
 * removed, integration down), or nothing set.
 */
import type { TicketBehavior } from "@/hooks/api/useTicketBehaviorsApi";
import { ticketingSyncOf } from "@/lib/organization-profile";

type AssigneeLabel = { kind: "none" } | { kind: "named"; name: string } | { kind: "unknown"; id: string };

/** The default assignee of *b*: its name, an unknown user (the id kept for the tooltip), or none. */
export function assigneeOf(b: Pick<TicketBehavior, "sync" | "assignee_name">): AssigneeLabel {
  const id = ticketingSyncOf(b.sync).assignee.trim();
  if (!id) return { kind: "none" };
  const name = b.assignee_name?.trim();
  return name ? { kind: "named", name } : { kind: "unknown", id };
}

/** The one text of the default assignee, read by the table's cell, sort, search and CSV export alike. */
export function assigneeText(b: Pick<TicketBehavior, "sync" | "assignee_name">, t: (key: string) => string): string {
  const assignee = assigneeOf(b);
  if (assignee.kind === "named") return assignee.name;
  return assignee.kind === "unknown" ? t("Unknown user") : t("Unassigned");
}
