// SPDX-License-Identifier: Apache-2.0

/**
 * The "CTEM case" trigger of the assignment form (#5222): a tile of its own in
 * the trigger picker beside "CTEM signal", saved as the `platform_event` trigger
 * underneath (one mechanism, no data change). It subscribes to one or more of
 * the `ctem_case.*` events; none picked saves every one of them. An assignment
 * already saved on those events alone reopens on this tile: {@link isCtemCaseTrigger}.
 */

import type { TriggerConfig } from "@/types";

/** The case events of the backend `PLATFORM_EVENTS` catalog, in the order the picker lists them. */
export const CTEM_CASE_EVENTS = [
  "ctem_case.opened",
  "ctem_case.reopened",
  "ctem_case.resolved",
  "ctem_case.sla_breached",
  "ctem_case.stalled",
  "ctem_case.retargeted",
  "ctem_case.deadline_at_risk",
  "ctem_case.owner_changed",
  "ctem_case.rescope_requested",
  "ctem_case.check_requested",
  "ctem_case.opening_changed",
  "ctem_case.validation_started",
  "ctem_case.validation_finished",
  "ctem_case.retest_requested",
] as const;

/** The tile of the trigger picker right after "CTEM signal": it saves a `platform_event` trigger. */
export const CTEM_CASE_TILE = "ctem_case";

/** Whether an event belongs to the CTEM case tile (and so leaves the generic Platform event list). */
export function isCtemCaseEvent(event: string): boolean {
  return (CTEM_CASE_EVENTS as readonly string[]).includes(event);
}

function eventsOf(config: TriggerConfig | undefined): string[] {
  const raw = (config as Record<string, unknown> | undefined)?.event;
  if (Array.isArray(raw)) return raw.filter((e): e is string => typeof e === "string");
  return typeof raw === "string" && raw ? [raw] : [];
}

/**
 * Whether a stored `platform_event` trigger is one the CTEM case tile shows: it
 * subscribes to case events only, with no filter, one-off watch, deadline or scope
 * the tile would drop (such a trigger stays on the Platform event tile, unchanged).
 */
export function isCtemCaseTrigger(triggerType: string, config: TriggerConfig | undefined): boolean {
  if (triggerType !== "platform_event" || !config) return false;
  const events = eventsOf(config);
  if (events.length === 0 || !events.every(isCtemCaseEvent)) return false;
  const raw = config as Record<string, unknown>;
  if (raw.once === true || raw.expires_at || (raw.scope !== undefined && raw.scope !== "own")) return false;
  const filter = raw.filter as Record<string, unknown> | undefined | null;
  return !filter || Object.keys(filter).length === 0;
}

/** The events the tile edits for a stored trigger: every case event it holds (none for anything else). */
export function ctemCaseDraft(triggerType: string, config: TriggerConfig | undefined): string[] {
  return isCtemCaseTrigger(triggerType, config) ? eventsOf(config) : [];
}

/** The `platform_event` trigger config the tile saves: the picked events, every case event when none is picked. */
export function ctemCaseConfig(events: readonly string[]): TriggerConfig {
  const picked: string[] = CTEM_CASE_EVENTS.filter((e) => events.includes(e));
  const saved: string[] = picked.length > 0 ? picked : [...CTEM_CASE_EVENTS];
  return { event: saved.length === 1 ? saved[0] : saved } as unknown as TriggerConfig;
}
