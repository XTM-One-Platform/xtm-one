/**
 * The pure parts of the MeraGPT console tabs - the feed's words, the model
 * kinds, the request id field and the cost of one request - kept free of React
 * so `node --test` runs them (`meragpt-console.test.ts`).
 */
import type { MeraGPTModelKind } from "@/types";
import type { FeedCopy } from "../platform-provider/feed-copy";

/** The platform MeraGPT LLM provider's words; every value is a catalog key. @i18n-keys */
export const MERAGPT_FEED_COPY = {
  label: "MeraGPT",
  description: "The MeraGPT provider the chat, the agents and the flows' Classify nodes can run on, fed with this integration's API key and the models you offer below.",
  overviewDescription: "The MeraGPT provider the chat, the agents and the flows' Classify nodes can run on, fed with this integration's API key.",
  follows: "Its API key follows this integration's: replacing the key here replaces it there.",
  createHint: "Offer the models you want below, then create the provider. It keeps a copy of this integration's API key, replaced whenever the key is replaced here.",
  adoptHint: "Linking an existing provider replaces its API key with this integration's and keeps its models.",
  pickProvider: "Pick a MeraGPT provider",
  adoptConfirm: "Its API key is replaced with this integration's, now and whenever the key is replaced here. Its models are kept.",
  unlinkConfirm: "The provider keeps running on the API key and the models it has; it no longer follows this integration's key.",
  created: "MeraGPT LLM provider created",
} as const satisfies FeedCopy;

/** What a model is served as; every label is a catalog key. @i18n-keys */
export const KIND_LABELS = {
  chat: "Chat model",
  decision: "Decision model",
} as const satisfies Record<MeraGPTModelKind, string>;

/** What each kind means, for its badge's tooltip; every value is a catalog key. @i18n-keys */
export const KIND_HINTS = {
  chat: "Answers on the OpenAI-compatible chat completions route, from the last user message. It calls no tools.",
  decision: "A decision model: picks one of the labels a flow's Classify node declares, with a probability per label. It does not chat.",
} as const satisfies Record<MeraGPTModelKind, string>;

const REQUEST_ID_RE = /^[A-Za-z0-9_-]{1,200}$/;

/** The request id typed in the lookup field, trimmed, or `null` when it is not one the API takes. */
export function requestIdFrom(text: string): string | null {
  const id = text.trim();
  return REQUEST_ID_RE.test(id) ? id : null;
}

/**
 * The cost of one request in USD. MeraGPT bills fractions of a cent
 * ($0.0000075), which a currency format rounds to $0.00: below a cent the
 * amount keeps two significant digits.
 */
export function formatRequestCost(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value) || value < 0) return "—";
  if (value === 0) return "$0";
  if (value >= 0.01) return `$${value.toFixed(4)}`;
  const rounded = Number(value.toPrecision(2));
  // Two significant digits: the first one sits at 10^floor(log10), the second one place further.
  const decimals = Math.min(12, 1 - Math.floor(Math.log10(rounded)));
  return `$${rounded.toFixed(decimals).replace(/0+$/, "")}`;
}
