// SPDX-License-Identifier: Apache-2.0

/** The recorded inbound webhook calls (`GET /audit-logs/webhook-calls`): their shape and the words of the page. */

import { adminObjectRoute } from "./admin-object-routes.ts";
import { MAX_AUDIT_LOG_RETENTION_DAYS } from "./audit-log-retention.ts";
import { type DateRange, resolveDateRange } from "./date-range.ts";

export interface WebhookCallRun {
  id: string;
  kind: "assignment" | "flow";
  name: string | null;
  flow_id: string | null;
}

/** What a call can reach, in the order the page names it. @i18n-keys */
export const WEBHOOK_REACHED_LABELS = {
  integration: "Integration",
  agent_account: "Agent account",
  channel_bot: "Channel bot",
  agent: "Agent",
  assignment: "Assignment",
  flow: "Flow",
  signal_source: "Signal source",
  ctem_source: "Signal source",
  conversation: "Conversation",
} as const;

export type WebhookReachedKind = keyof typeof WEBHOOK_REACHED_LABELS;

export interface WebhookCallObject {
  kind: WebhookReachedKind;
  id: string;
  /** Its name now, or the one it had at the time of the call once `deleted`. */
  name: string;
  /** What the page of a signal source is opened by. */
  source_key: string | null;
  deleted: boolean;
}

export interface WebhookReachedObject extends WebhookCallObject {
  outcome: string;
  reason_code: string;
  runs: string[];
  /** How many of the calls counted in the row reached it. */
  calls: number;
}

/** One call, or an hour of verified calls that are only counted (`id` null, `count` of them). */
export interface WebhookCall {
  id: string | null;
  at: string;
  route: string;
  target: string;
  target_name: string | null;
  provider: string;
  provider_name: string;
  event: string;
  address: string | null;
  /** Calls of many senders and targets counted together, past the counters of an hour. */
  others: boolean;
  user_agent: string;
  size: number | null;
  verdict: string;
  proofs: string[];
  /** A key of `WEBHOOK_REASON_LABELS`, empty when there is nothing to explain. */
  reason_code: string;
  /** The platform's own words on a sender it could not authenticate, in English. */
  reason: string;
  outcome: string;
  runs: string[];
  run_links: WebhookCallRun[];
  /** Empty on a counted row, and on a call recorded before they were kept. */
  method: string;
  /** The address called, its secrets masked. */
  url: string;
  /** `null` when it was not recorded. */
  reached: { objects: WebhookReachedObject[]; cut: boolean } | null;
  count: number;
  window_seconds: number | null;
}

export interface WebhookSender {
  address: string | null;
  /** The calls past the counters of one hour, whose addresses are not told apart. */
  others: boolean;
  total: number;
  verified: number;
  unverified: number;
  refused: number;
  url_check: number;
}

export interface WebhookCallsResponse {
  since: string;
  until: string;
  counts_since: string;
  retention_days: number;
  max_rows_per_hour: number;
  calls: WebhookCall[];
  total: number;
  verdicts: Record<string, number>;
  outcomes: Record<string, number>;
  providers: { provider: string; name: string; count: number }[];
  targets: { target: string; name: string | null; count: number }[];
  reached: (WebhookCallObject & { count: number })[];
  senders: WebhookSender[];
  senders_total: number;
  left_out: number;
  not_attributed: number;
  not_recorded: number;
}

/** Whether the sender was authenticated. @i18n-keys */
export const WEBHOOK_VERDICT_LABELS = {
  verified: "Verified",
  unverified: "Accepted, not verified",
  refused: "Refused",
  url_check: "URL check",
} as const;

export const WEBHOOK_VERDICT_VARIANTS: Record<string, "success" | "warning" | "destructive" | "secondary"> = {
  verified: "success",
  unverified: "warning",
  refused: "destructive",
  url_check: "secondary",
};

/** What became of the call. @i18n-keys */
export const WEBHOOK_OUTCOME_LABELS = {
  runs_started: "Run started",
  not_started: "No run started",
  handled: "Passed on",
  no_match: "Nothing matched",
  filtered: "Filtered out",
  duplicate: "Received twice",
  failed: "Failed",
  not_processed: "Not processed",
} as const;

/** How the sender was authenticated. @i18n-keys */
export const WEBHOOK_PROOF_LABELS = {
  signature: "Signature",
  token: "Shared token",
  subscription: "Provider subscription",
  signed_token: "Signed token",
} as const;

/** Why a call was refused, failed or started nothing (`REASON_CODES` of webhook_deliveries.py). @i18n-keys */
export const WEBHOOK_REASON_LABELS = {
  not_authenticated:
    "The sender could not be authenticated: its signature or token is missing, wrong or not set up on the platform.",
  unknown_subscription: "No notification in the call belongs to a subscription of this platform.",
  no_receiver: "Nothing receives calls at this URL: what it names does not exist, is turned off or takes no webhook.",
  malformed: "The content of the call is not what this URL expects.",
  too_large: "The call is larger than this URL accepts.",
  too_many_calls: "The sender made too many calls in a short time.",
  not_allowed: "The platform did not allow this call.",
  runs_busy: "No run started: too many runs were already running or waiting.",
  runs_off: "No run started: the agent, the flow or AI is turned off, has no active owner or is not covered by the licence.",
  unavailable: "The platform could not process the call at that moment.",
  platform_error: "An error on the platform stopped the call. The application logs give its cause.",
  interrupted: "The call was cut before the platform answered it.",
} as const;

/** What a target is, for one named after its provider, or that is not on the platform. @i18n-keys */
const WEBHOOK_TARGET_LABELS = {
  provider: "{provider} events",
  notification: "{provider} notifications",
  channel: "{provider} channel",
  agent_account: "{provider} agent accounts",
  assignment: "Unknown or deleted assignment",
  integration: "Unknown or deleted integration",
  flow: "Unknown or deleted flow",
  ctem_source: "Unknown or deleted signal source",
} as const;

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** The label of *value* in one of the tables above, the value itself when the table does not hold it. */
export function webhookLabel(labels: Readonly<Record<string, string>>, value: string, t_i18n: Translate): string {
  const label: string | undefined = labels[value];
  return label ? t_i18n(label) : value;
}

/** The target of a call in words: its name, or what it is; never an id. */
export function webhookTargetLabel(target: string, name: string | null, providerName: string, t_i18n: Translate): string {
  if (name) return name;
  const label: string | undefined = (WEBHOOK_TARGET_LABELS as Readonly<Record<string, string>>)[target.split(":")[0]];
  return label ? t_i18n(label, { provider: providerName }) : t_i18n("Unknown webhook URL");
}

/** What a call was sent to: many URLs for the calls counted together. */
export function webhookCallTarget(call: WebhookCall, t_i18n: Translate): string {
  return call.others ? t_i18n("Several webhook URLs") : webhookTargetLabel(call.target, call.target_name, call.provider_name, t_i18n);
}

/** Who sent a call, or the calls of a sender. */
export function webhookSenderLabel(sender: { address: string | null; others: boolean }, t_i18n: Translate): string {
  return sender.address ?? (sender.others ? t_i18n("Other addresses") : t_i18n("Unknown"));
}

/** Where a run opens. */
export function webhookRunHref(run: WebhookCallRun): string {
  return run.kind === "flow" ? `/flows/library/${run.flow_id}?run=${run.id}` : `/operations/executions/${run.id}`;
}

/** The columns and filters of the list that name what a call reached, and the kinds each one holds. */
export const WEBHOOK_REACHED_COLUMNS = {
  integration: ["integration"],
  account: ["agent_account", "channel_bot"],
  agent: ["agent"],
  assignment: ["assignment", "flow"],
} as const satisfies Record<string, readonly WebhookReachedKind[]>;

/** The name of an object a call reached, saying when it is deleted. */
export function webhookObjectLabel(object: WebhookCallObject, t_i18n: Translate): string {
  return object.deleted ? `${object.name} ${t_i18n("(deleted)")}` : object.name;
}

/** Where an object a call reached opens for an administrator (the rule of the Objects page); `null` opens nothing. */
export function webhookObjectHref(object: WebhookCallObject, ctem: boolean): string | null {
  if (object.deleted) return null;
  switch (object.kind) {
    case "agent_account":
      return `/profile/agent-accounts/${object.id}`;
    case "signal_source":
    case "ctem_source": {
      const key = object.kind === "ctem_source" ? `webhook:${object.id}` : object.source_key;
      return ctem && key ? `/ctem/signals/configuration/sources/${encodeURIComponent(key)}` : null;
    }
    default:
      return adminObjectRoute(object.kind, object.id);
  }
}

export const WEBHOOK_CALLS_PATH = "/logs/webhook-calls";

/** A day past the longest audit log retention, which the calls follow: no time range reads every call kept. */
const EVERYTHING_MS = (MAX_AUDIT_LOG_RETENTION_DAYS + 1) * 24 * 60 * 60 * 1000;

/** The instants of *range*; none asks for every call kept, where the API alone would read one day. */
export function webhookCallDates(range: DateRange): { date_from?: string; date_to?: string } {
  return { date_from: new Date(Date.now() - EVERYTHING_MS).toISOString(), ...resolveDateRange(range) };
}
