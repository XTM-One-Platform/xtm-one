/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * The `platform_event` trigger: an assignment that starts when
 * something happens inside XTM One (a work item note, a run that fails, a
 * render that finishes). The catalog is served by
 * `GET /assignments/platform-events`, the same one the agent builder's
 * `list_platform_events` tool reads.
 */

import type { TriggerConfig } from "@/types";

/** One event of the catalog. */
export interface PlatformEventSpec {
  event: string;
  description: string;
  /** The payload fields a filter can name (dotted paths). */
  filter_keys: string[];
}

/** One row of the filter editor: a payload field and the value wanted. */
export interface PlatformFilterRow {
  key: string;
  value: string;
}

/**
 * The name a person reads for each platform event, in place of its key (UX #9882
 * r2 B2). Every key of the backend `PLATFORM_EVENTS` catalog has one: pinned by
 * backend/tests/test_platform_event_labels.py. Read through `platformEventLabel`. @i18n-keys
 */
const PLATFORM_EVENT_LABELS = {
  "work_item.note_added": "Work item note added",
  "work_item.status_changed": "Work item status changed",
  "work_item.claimed": "Work item claimed",
  "work_item.claim_released": "Work item claim released",
  "work_item.completed": "Work item completed",
  "work_item.released": "Work item released",
  "work_item.release_exhausted": "Work item no longer dispatched",
  "work_item.past_due": "Work item past due",
  "work_item.needs_human": "Work item waits for a person",
  "work_item.wait_cycle": "Work items wait on each other",
  "run.completed": "Run completed",
  "run.failed": "Run failed",
  "run.orphaned": "Run ended unfinished",
  "run.suppressed": "Delivery not run, assignment busy",
  "run.friction_recorded": "Friction recorded",
  "run.completed_with_undisposed_frictions": "Run ended with open frictions",
  "a2a.delegation.completed": "Partner answer arrived",
  "a2a.ticket.status_changed": "Partner ticket status changed",
  "background_task.completed": "Background task completed",
  "background_task.failed": "Background task failed",
  "video.render.finished": "Video render finished",
  "video.render.failed": "Video render failed",
  "video.scene_preview.finished": "Scene preview finished",
  "video.scene_preview.failed": "Scene preview failed",
  "video.clip.ready": "AI shot ready",
  "video.clip.failed": "AI shot failed",
  "video.music.ready": "AI music ready",
  "video.music.failed": "AI music failed",
  "agent_account.owner_sent": "Mailbox owner sent an email",
  "agent_account.message_failed": "Agent account failed on a message",
  "platform.release.deployed": "New release deployed",
  "integration.version.changed": "Connected platform upgraded",
  "integration.connected": "Integration signed in",
  "ctem_case.opened": "CTEM case opened",
  "ctem_case.reopened": "CTEM case reopened",
  "ctem_case.resolved": "CTEM case resolved",
  "ctem_case.sla_breached": "CTEM case past its SLA",
  "ctem_case.stalled": "CTEM case waiting on nobody",
  "ctem_case.retargeted": "CTEM case moved to a new fixed version",
  "ctem_case.deadline_at_risk": "CTEM case compliance deadline at risk",
  "ctem_case.owner_changed": "CTEM case changed owner",
  "ctem_case.rescope_requested": "CTEM case loop run again on request",
  "ctem_case.check_requested": "CTEM case check asked for",
  "ctem_case.opening_changed": "CTEM case opening turned on or off",
  "ctem_case.validation_started": "CTEM case validation started",
  "ctem_case.validation_finished": "CTEM case validation finished",
  "ctem_case.retest_requested": "CTEM case re-test requested",
  "ctem_signal.recorded": "CTEM signal recorded",
  "ctem_signal.triaged": "CTEM signal triaged",
  "platform.default_model_route.changed": "Default model route changed",
  "timer.due": "Timer due",
  "assignment.paused": "Assignment paused",
  "training_job.delivered": "Training job delivered",
  "training_job.due": "Training job due",
  "training_job.planned": "Training job planned",
  "training_job.scored": "Training job scored",
  "training_job.status_changed": "Training job status changed",
} as const;

/**
 * What each platform event means for a person, one short line shown under its label in
 * the event picker (#5300): never the backend's description, which names files, issues
 * and payload fields. Every key of the backend `PLATFORM_EVENTS` catalog has one: pinned
 * by backend/tests/test_platform_event_labels.py. Read through `platformEventMeaning`. @i18n-keys
 */
const PLATFORM_EVENT_MEANINGS = {
  "work_item.note_added": "A note was added to a work item.",
  "work_item.status_changed": "A work item moved to another status.",
  "work_item.claimed": "An agent or a run took a work item.",
  "work_item.claim_released": "The holder of a work item gave it back.",
  "work_item.completed": "A work item was done or cancelled.",
  "work_item.released": "A blocked work item reopened once what it waited for was done.",
  "work_item.release_exhausted": "A work item failed too many times and is no longer dispatched.",
  "work_item.past_due": "An open work item passed its due date.",
  "work_item.needs_human": "A work item started waiting for a person's decision.",
  "work_item.wait_cycle": "Blocked work items waited on each other and one was released.",
  "run.completed": "A run finished.",
  "run.failed": "A run failed.",
  "run.orphaned": "A run stopped before finishing while holding work items.",
  "run.suppressed": "A webhook arrived while its assignment was busy and did not run; it can be re-run from Platform Health.",
  "run.friction_recorded": "A run met a problem worth fixing.",
  "run.completed_with_undisposed_frictions": "A run ended with problems nobody sorted yet.",
  "a2a.delegation.completed": "A partner agent answered work delegated to it.",
  "a2a.ticket.status_changed": "A partner agent changed the status of a ticket filed with it.",
  "background_task.completed": "A background task finished.",
  "background_task.failed": "A background task failed.",
  "video.render.finished": "A video render is ready.",
  "video.render.failed": "A video render failed.",
  "video.scene_preview.finished": "A scene preview is ready.",
  "video.scene_preview.failed": "A scene preview failed.",
  "video.clip.ready": "An AI shot is ready.",
  "video.clip.failed": "An AI shot failed.",
  "video.music.ready": "An AI music track is ready.",
  "video.music.failed": "An AI music track failed.",
  "agent_account.owner_sent": "The owner of a mailbox sent an email from it themselves.",
  "agent_account.message_failed": "An agent account could not handle a message it received.",
  "platform.release.deployed": "A new version of the platform started serving.",
  "integration.version.changed": "A connected OpenCTI, OpenAEV or OpenCRQ platform changed version.",
  "integration.connected": "The person asked to sign an integration in did so with their own account.",
  "ctem_case.opened": "A CTEM case was opened from a confirmed exposure.",
  "ctem_case.reopened": "A resolved CTEM case reopened after a failed re-test.",
  "ctem_case.resolved": "A CTEM case was resolved.",
  "ctem_case.sla_breached": "An open CTEM case passed its SLA.",
  "ctem_case.stalled": "An open CTEM case has waited on nobody for too long.",
  "ctem_case.retargeted": "An upgrade CTEM case moved to a newer fixed version.",
  "ctem_case.deadline_at_risk": "A CTEM case covers a compliance deadline that is close or passed.",
  "ctem_case.owner_changed": "A CTEM case got a new owner.",
  "ctem_case.rescope_requested": "Someone asked to run the loop again on a CTEM case.",
  "ctem_case.check_requested": "A person asked for a check of an open CTEM case.",
  "ctem_case.opening_changed": "An administrator turned CTEM case opening on or off.",
  "ctem_case.validation_started": "A validation of a CTEM case started in OpenAEV.",
  "ctem_case.validation_finished": "A validation result of a CTEM case arrived from OpenAEV.",
  "ctem_case.retest_requested": "The ticket of a CTEM case was closed, so its fix is tested again.",
  "ctem_signal.recorded": "A new CTEM signal was seen.",
  "ctem_signal.triaged": "The scope verdict of a CTEM signal changed.",
  "platform.default_model_route.changed": "A default model of the platform changed.",
  "timer.due": "A timer set by an agent reached its time.",
  "assignment.paused": "An assignment was switched off.",
  "training_job.delivered": "A training job was delivered.",
  "training_job.due": "A planned training job reached its start time.",
  "training_job.planned": "A training job was planned.",
  "training_job.scored": "A training job got its score.",
  "training_job.status_changed": "A training job changed status.",
} as const;

/** The name a person reads for each event family, the picker's section header (#5300). @i18n-keys */
const PLATFORM_EVENT_FAMILY_LABELS = {
  work_item: "Work items",
  run: "Runs",
  a2a: "Partner agents",
  background_task: "Background tasks",
  video: "Videos",
  agent_account: "Agent Accounts",
  platform: "Platform",
  integration: "Integrations",
  ctem_case: "CTEM cases",
  ctem_signal: "CTEM signals",
  timer: "Timers",
  assignment: "Assignments",
  training_job: "Training jobs",
} as const;

function lookup<T extends Record<string, string>>(table: T, key: string): string | null {
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key as keyof T] : null;
}

/** The catalog label of a platform event (an English key for `t_i18n`), or null for an event it does not list. */
export function platformEventLabel(event: string): string | null {
  return lookup(PLATFORM_EVENT_LABELS, event);
}

/** The one-line meaning of a platform event (an English key for `t_i18n`), or null for an event it does not list. */
export function platformEventMeaning(event: string): string | null {
  return lookup(PLATFORM_EVENT_MEANINGS, event);
}

/** The family of an event, its name up to the first dot: `work_item`, `run`, `video`. */
export function platformEventFamily(event: string): string {
  const dot = event.indexOf(".");
  return dot > 0 ? event.slice(0, dot) : event;
}

/** The section header of an event's family (an English key for `t_i18n`), or null for a family it does not list. */
export function platformEventFamilyLabel(event: string): string | null {
  return lookup(PLATFORM_EVENT_FAMILY_LABELS, platformEventFamily(event));
}

/** The rows the editor shows for a stored filter: one per key, a scalar value as text. */
export function platformFilterRows(filter: Record<string, unknown> | null | undefined): PlatformFilterRow[] {
  return Object.entries(filter ?? {}).map(([key, value]) => ({
    key,
    value: typeof value === "string" ? value : JSON.stringify(value),
  }));
}

/**
 * The filter a set of rows saves: rows without a field or a value are left
 * out, the last row of a repeated field wins, and `undefined` when nothing
 * is left (the trigger then takes every event of its kind in its scope).
 */
export function platformFilterFromRows(rows: readonly PlatformFilterRow[]): Record<string, string> | undefined {
  const out: Record<string, string> = {};
  for (const { key, value } of rows) {
    const k = key.trim();
    const v = value.trim();
    if (k && v) out[k] = v;
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

/**
 * Whether a trigger's deadline (`expires_at`, standing trigger or one-off watch) is still ahead:
 * `active` before it, `ended` once it passed; `null` without a deadline. A deadline that does not
 * parse is `ended`, as the platform reads it (it never delivers to it).
 */
export function platformDeadlineState(
  expiresAt: string | null | undefined,
  now: Date = new Date(),
): "active" | "ended" | null {
  if (!expiresAt) return null;
  const deadline = Date.parse(expiresAt);
  return Number.isFinite(deadline) && deadline > now.getTime() ? "active" : "ended";
}

/** A deadline a draft may save: none, or one that parses and is still ahead. */
export function platformDeadlineSavable(expiresAt: string | undefined, now: Date = new Date()): boolean {
  return !expiresAt || platformDeadlineState(expiresAt, now) === "active";
}

/**
 * A one-off watch's state: `armed` until its first event, then `fired`; `expired` when its deadline
 * passed (or does not parse) before any event, the platform no longer delivering to it; `null` for
 * a standing trigger (its deadline reads through {@link platformDeadlineState}).
 */
export function platformWatchState(
  config: { once?: boolean; fired_event_id?: string; expires_at?: string } | null | undefined,
  now: Date = new Date(),
): "armed" | "fired" | "expired" | null {
  if (config?.once !== true) return null;
  if (config.fired_event_id) return "fired";
  return platformDeadlineState(config.expires_at, now) === "ended" ? "expired" : "armed";
}

/**
 * Whether a platform event trigger no longer starts runs: a one-off watch that
 * {@link platformWatchState fired} (it starts nothing more until saved again) or
 * {@link platformWatchState expired}, or any trigger whose {@link platformDeadlineState deadline
 * ended}. The assignment page and the agent Overview assignment list show it as "Ended" (status
 * tile, header badge) instead of "Active"; `false` for every other trigger type.
 */
export function platformTriggerEnded(
  triggerType: string,
  config: { once?: boolean; fired_event_id?: string; expires_at?: string } | null | undefined,
  now: Date = new Date(),
): boolean {
  if (triggerType !== "platform_event" || !config) return false;
  const watch = platformWatchState(config, now);
  return watch === "fired" || watch === "expired" || platformDeadlineState(config.expires_at, now) === "ended";
}

/** The scopes a platform event trigger takes (`services/platform_events`): own (the default), fleet or all. */
export type PlatformEventScope = "own" | "fleet" | "all";

/** A stored or picked scope read back as one the editor holds; anything unknown is the default, own. */
export function platformEventScope(value: unknown): PlatformEventScope {
  return value === "all" || value === "fleet" ? value : "own";
}

/** What the platform event editor holds while the trigger is edited. */
export interface PlatformEventDraft {
  /** The events subscribed to: the editor picks one, a list saved by the agent builder is kept until changed. */
  events: string[];
  rows: PlatformFilterRow[];
  /** "own" the agent's objects, "fleet" those of its home fleet's members, "all" every one (an administrator's assignment). */
  scope: PlatformEventScope;
  once: boolean;
  /** The subscription's deadline (an ISO instant with its offset), optional: past it the trigger no longer starts a run. */
  expiresAt?: string;
  /** The assignment watches the objects of its events without working them (`trigger_config.role = "observer"`). */
  observer?: boolean;
}

export function platformEventDraft(config: TriggerConfig | undefined): PlatformEventDraft {
  // The agent builder may save a list of events; the TriggerConfig type names one.
  const raw = config?.event as string | string[] | undefined;
  const events = Array.isArray(raw) ? raw : raw ? [raw] : [];
  return {
    events,
    rows: platformFilterRows(config?.filter as Record<string, unknown> | undefined),
    scope: platformEventScope(config?.scope),
    once: config?.once === true,
    ...(typeof config?.expires_at === "string" && config.expires_at ? { expiresAt: config.expires_at } : {}),
    ...(config?.role === "observer" ? { observer: true } : {}),
  };
}

/** The trigger config a draft saves; a saved watch is armed again (no `fired_event_id`), its deadline kept. */
export function platformEventConfig(draft: PlatformEventDraft): TriggerConfig {
  const config: TriggerConfig = {};
  if (draft.events.length === 1) config.event = draft.events[0];
  if (draft.events.length > 1) (config as unknown as Record<string, unknown>).event = draft.events;
  // A platform event filter names payload fields, not the integration filter keys TriggerConfig types.
  const filter = platformFilterFromRows(draft.rows);
  if (filter) config.filter = filter as unknown as TriggerConfig["filter"];
  if (draft.scope !== "own") config.scope = draft.scope;
  if (draft.once) config.once = true;
  if (draft.expiresAt) config.expires_at = draft.expiresAt;
  if (draft.observer) config.role = "observer";
  return config;
}
