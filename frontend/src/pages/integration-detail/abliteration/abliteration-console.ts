/**
 * The pure parts of the Abliteration console tabs - labels, the cost chart's
 * rows and the spend limit field - kept free of React so `node --test` runs
 * them (`abliteration-console.test.ts`).
 */
import type { AbliterationCostGroup, AbliterationSeries, AbliterationStanding } from "@/types";
import type { FeedCopy } from "../platform-provider/feed-copy";

/** The organization's standing, as a label and a badge tone; every label is a catalog key. @i18n-keys */
export const STANDING_LABELS = {
  good: "In good standing",
  payment_required: "Payment required",
  past_due: "Past due",
  blocked: "Blocked",
} as const satisfies Record<AbliterationStanding, string>;

export const STANDING_TONES: Record<AbliterationStanding, "success" | "warning" | "destructive"> = {
  good: "success",
  payment_required: "warning",
  past_due: "warning",
  blocked: "destructive",
};

/** How the cost chart splits a day; every label is a catalog key. @i18n-keys */
export const COST_GROUP_LABELS = {
  total: "Total",
  project: "Per project",
  line_item: "Per line item",
} as const satisfies Record<AbliterationCostGroup, string>;

/** The windows the Usage tab offers, in days. */
export const WINDOWS = [7, 30, 90] as const;

/** The series of the costs answer as the rows the cost-over-time chart draws (`{date, model, cost}`). */
export function chartRows(series: AbliterationSeries[]): { date: string; model: string; cost: number }[] {
  return series.flatMap((s) => s.points.map((p) => ({ date: p.x, model: s.name, cost: p.y })));
}

/** The spend limit field as the API takes it: a positive amount with at most 6 decimals, or "invalid". */
export function parsedAmount(text: string): number | "invalid" {
  const trimmed = text.trim().replace(",", ".");
  if (!/^\d{1,12}(\.\d{1,6})?$/.test(trimmed)) return "invalid";
  const value = Number(trimmed);
  return value > 0 ? value : "invalid";
}

/** The alert threshold field: blank = none, else a share from 0 to 100. */
export function parsedPercent(text: string): number | null | "invalid" {
  if (!text.trim()) return null;
  const value = Number(text.trim().replace(",", "."));
  return Number.isFinite(value) && value >= 0 && value <= 100 ? value : "invalid";
}

/** Month-to-date cost over the monthly limit, as a 0-100 share; `null` without a limit. */
export function spendShare(monthToDate: number | null, limit: number | null | undefined): number | null {
  if (monthToDate === null || !limit || limit <= 0) return null;
  return Math.min(100, Math.max(0, (monthToDate / limit) * 100));
}

/**
 * The platform Abliteration LLM provider's words: it runs on the Project API
 * key, never on the Admin API key (which Abliteration refuses for inference).
 * Every value is a catalog key. @i18n-keys
 */
export const ABLITERATION_FEED_COPY = {
  label: "Abliteration",
  description: "The Abliteration provider every agent and the chat can run on, fed with this integration's Project API key and the models you offer below.",
  overviewDescription: "The Abliteration provider every agent and the chat can run on, fed with this integration's Project API key.",
  follows: "Its API key follows this integration's Project API key: replacing that key here replaces it there.",
  createHint: "Offer the models you want below, then create the provider. It keeps a copy of this integration's Project API key, replaced whenever that key is replaced here.",
  adoptHint: "Linking an existing provider replaces its API key with this integration's Project API key and keeps its models.",
  pickProvider: "Pick an Abliteration provider",
  adoptConfirm: "Its API key is replaced with this integration's Project API key, now and whenever that key is replaced here. Its models are kept.",
  unlinkConfirm: "The provider keeps running on the API key and the models it has; it no longer follows this integration's Project API key.",
  created: "Abliteration LLM provider created",
} as const satisfies FeedCopy;
