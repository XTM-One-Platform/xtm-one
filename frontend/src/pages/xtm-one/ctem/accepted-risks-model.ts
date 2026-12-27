// SPDX-License-Identifier: Apache-2.0

/** The words and the URL state of the accepted risks page (#6744). Pure. */
import type { AcceptedRiskGroup, AcceptedRiskScope } from "@/hooks/api/useCtemAcceptedRisksApi";
import { utcDayIn } from "./case-acceptance";

/** The prefix of the page's keys in the URL; the notice before the end links with it (`ctem_accepted_risk_notice.py`). */
export const RISKS_URL_KEY = "ar_";
export const RISKS_SCOPE_PARAM = "ar_scope";
export const RISKS_GROUP_PARAM = "ar_group";
export const RISKS_VIEWS_STORAGE_KEY = "xtm.ctem-accepted-risks.views";

export const RISK_SCOPES = ["active", "ending_soon", "ended", "all"] as const satisfies readonly AcceptedRiskScope[];
/** English, translated where drawn. @i18n-keys */
export const RISK_SCOPE_LABEL = {
  active: "Active",
  ending_soon: "Ending soon",
  ended: "Ended",
  all: "All",
} as const satisfies Record<AcceptedRiskScope, string>;

export function readRiskScope(raw: string | null): AcceptedRiskScope {
  return RISK_SCOPES.find((scope) => scope === raw) ?? "active";
}

export const RISK_GROUPS = ["none", "accepted_by", "origin", "product", "month"] as const satisfies readonly (AcceptedRiskGroup | "none")[];
export type RiskGroupBy = (typeof RISK_GROUPS)[number];
/** English, translated where drawn. @i18n-keys */
export const RISK_GROUP_LABEL = {
  none: "No grouping",
  accepted_by: "Accepted by",
  origin: "Comes from",
  product: "Product",
  month: "Month it ends",
} as const satisfies Record<RiskGroupBy, string>;

export function readRiskGroup(raw: string | null): RiskGroupBy {
  return RISK_GROUPS.find((group) => group === raw) ?? "none";
}

/** The toggles beside the scope: each sets one value of one column filter, so a link and the Filters panel agree. */
export const RISK_TOGGLES = ["mine", "reported", "known_exploited", "no_end"] as const;
export type RiskToggle = (typeof RISK_TOGGLES)[number];
/** English, translated where drawn. @i18n-keys */
export const RISK_TOGGLE_LABEL = {
  mine: "Accepted by me",
  reported: "Still reported",
  known_exploited: "Known exploited",
  no_end: "No end date",
} as const satisfies Record<RiskToggle, string>;

/** The filter and the value a toggle sets; null for "me" before the reader is known. */
export function riskToggleFilter(toggle: RiskToggle, me: string | null): [string, string] | null {
  if (toggle === "mine") return me ? ["accepted_by", me] : null;
  if (toggle === "reported") return ["reported", "yes"];
  if (toggle === "known_exploited") return ["known_exploited", "yes"];
  return ["ends", "none"];
}

/** English words of the API's codes, by filter; a filter absent here names people, teams or products. @i18n-keys */
export const RISK_VALUE_LABEL = {
  status: { active: "Active", ended: "Ended", expired: "Expired" },
  origin: { case: "A case", direct: "Added directly" },
  via: {
    card: "Decision card",
    case: "Case page",
    bulk: "Several cases at once",
    agent: "An agent, from a person's answer",
    direct: "Added directly",
    policy: "Former exposure policy",
    unknown: "Not known",
  },
  reason_source: {
    person: "The person's own words",
    card: "The text the card proposed",
    none: "No reason was given",
    unknown: "Not known",
  },
  subject: {
    flaw: "Flaw",
    named: "Product or finding",
    asset: "Asset",
    software: "Software",
    identity: "Identity",
    third_party: "Third party",
    vulnerability: "Vulnerability",
    threat: "Threat",
    code: "Code",
  },
  covers: { everywhere: "Everywhere", place: "Named devices or groups", devices: "Devices of the case", no_device: "No device" },
  priority: { P1: "P1", P2: "P2", P3: "P3", unknown: "Not known" },
  reported: { yes: "Still reported", no: "No longer reported", unknown: "Not known" },
  known_exploited: { yes: "Yes", no: "No", unknown: "Not known" },
  held: { yes: "Holds signals", no: "Holds no signal" },
  primary_asset: { yes: "Touches a primary asset", no: "No primary asset", unknown: "Not known" },
  changed_by: { person: "A person", agent: "An agent", platform: "The platform" },
  ends: { "14": "Within 14 days", "30": "Within 30 days", "90": "Within 90 days", later: "Later than 90 days", none: "No end date" },
  accepted: { "7": "In the last 7 days", "30": "In the last 30 days", "90": "In the last 90 days", older: "More than 90 days ago", unknown: "Not known" },
} as const satisfies Record<string, Record<string, string>>;

/** The filter value of a flag that may not have been read: null is "unknown", never "no". */
export function flagValue(flag: boolean | null): "yes" | "no" | "unknown" {
  return flag === null ? "unknown" : flag ? "yes" : "no";
}

/** The words of the value of a filter; undefined when it is a name of its own. */
export function riskValueLabel(filter: string, value: string): string | undefined {
  const words: Record<string, Record<string, string>> = RISK_VALUE_LABEL;
  return words[filter]?.[value];
}

/** The parameters a saved view keeps: the page's own, the page number aside. */
export function riskViewParam(key: string): boolean {
  return key.startsWith(RISKS_URL_KEY) && key !== `${RISKS_URL_KEY}page`;
}

/** How long a risk is accepted unless a person says otherwise; a later day may be picked. */
const DEFAULT_DAYS = 90;
export const defaultEndDay = (now?: number): string => utcDayIn(DEFAULT_DAYS, now);
export const firstEndDay = (now?: number): string => utcDayIn(1, now);

/** Whole days until *iso*, never below 0. */
export function daysLeft(iso: string, now: number): number {
  return Math.max(0, Math.floor((Date.parse(iso) - now) / 86_400_000));
}

/** Whether the case of a risk is still accepted on it: ending the risk then reopens the case. */
export function reopensItsCase(risk: { status: string; case: { state: string } | null }): boolean {
  return risk.status === "active" && risk.case?.state === "accepted_risk";
}
