// SPDX-License-Identifier: Apache-2.0

/**
 * What a person may create, from `/auth/me` `capabilities` (#4093): the union of
 * their groups' roles, else the platform default role (`backend/app/services/capabilities.py`).
 * The UI hides an action the person lacks; the server refuses it whatever the UI shows.
 */
import type { User } from "@/types";

/** The general capability names the server knows, in its order (what a person may create). */
const GENERAL_CAPABILITIES = [
  "agents.create",
  "fleets.create",
  "automations.create",
  "integrations.create",
  "knowledge.create",
  "sharing.groups",
  "chat.use",
  "api.keys",
] as const;

/** The CTEM capabilities (#5157): who reads and who decides on CTEM signals and cases. */
const CTEM_CAPABILITIES = ["ctem.signals.view", "ctem.cases.view", "ctem.cases.decide"] as const;

/** Every capability the server knows, in its order. */
export const CAPABILITIES = [...GENERAL_CAPABILITIES, ...CTEM_CAPABILITIES] as const;

export type Capability = (typeof CAPABILITIES)[number];

/** @i18n-keys */
export const CAPABILITY_LABELS = {
  "agents.create": "Create agents",
  "fleets.create": "Create fleets",
  "automations.create": "Create automations",
  "integrations.create": "Create integrations and tools",
  "knowledge.create": "Create knowledge bases",
  "sharing.groups": "Share with groups and people",
  "chat.use": "Chat with agents",
  "api.keys": "Create API keys",
  "ctem.signals.view": "View CTEM signals",
  "ctem.cases.view": "View CTEM cases",
  "ctem.cases.decide": "Decide on CTEM cases",
} as const satisfies Record<Capability, string>;

/** @i18n-keys */
export const CAPABILITY_HINTS = {
  "agents.create": "Create an agent from scratch, a template, an import or a copy.",
  "fleets.create": "Create a fleet and add members to it.",
  "automations.create": "Create assignments, flows, triggers and webhooks.",
  "integrations.create": "Create integrations, MCP servers and custom tools.",
  "knowledge.create": "Create knowledge bases.",
  "sharing.groups": "Share an object with a group or with people.",
  "chat.use": "Chat with the agents shared with them.",
  "api.keys": "Create personal API keys.",
  "ctem.signals.view": "Read every CTEM signal of the organization.",
  "ctem.cases.view": "Read every CTEM case of the organization: lists, case page, history.",
  "ctem.cases.decide": "Triage signals, change cases and answer the case decisions. Their agents get the same reach.",
} as const satisfies Record<Capability, string>;

/**
 * Whether `user` holds `capability`. An administrator holds every one; a server that does
 * not send the list yet (an older build) narrows nothing, as before roles existed.
 */
export function hasCapability(user: Pick<User, "role" | "capabilities"> | undefined, capability: Capability): boolean {
  if (!user) return false;
  if (user.role === "admin") return true;
  if (!Array.isArray(user.capabilities)) return true;
  return user.capabilities.includes(capability);
}
