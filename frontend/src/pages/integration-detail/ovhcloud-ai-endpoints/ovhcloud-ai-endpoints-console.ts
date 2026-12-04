/**
 * The pure parts of the OVHcloud AI Endpoints console tab - the feed's words
 * and the model kinds - kept free of React so `node --test` runs them
 * (`ovhcloud-ai-endpoints-console.test.ts`).
 */
import type { OVHcloudAIEndpointsModelKind } from "@/types";
import type { FeedCopy } from "../platform-provider/feed-copy";

/** The platform OVHcloud AI Endpoints LLM provider's words; every value is a catalog key. @i18n-keys */
export const OVHCLOUD_AI_ENDPOINTS_FEED_COPY = {
  label: "OVHcloud AI Endpoints",
  description: "The OVHcloud AI Endpoints provider the chat and the agents can run on, fed with this integration's API key and the chat models you offer below.",
  overviewDescription: "The OVHcloud AI Endpoints provider the chat and the agents can run on, fed with this integration's API key.",
  follows: "Its API key follows this integration's: replacing the key here replaces it there.",
  createHint: "Offer the chat models you want below, then create the provider. It keeps a copy of this integration's API key, replaced whenever the key is replaced here.",
  adoptHint: "Linking an existing provider replaces its API key with this integration's and keeps its models.",
  pickProvider: "Pick an OVHcloud AI Endpoints provider",
  adoptConfirm: "Its API key is replaced with this integration's, now and whenever the key is replaced here. Its models are kept.",
  unlinkConfirm: "The provider keeps running on the API key and the models it has; it no longer follows this integration's key.",
  created: "OVHcloud AI Endpoints LLM provider created",
} as const satisfies FeedCopy;

/** What a model is served as; every label is a catalog key. @i18n-keys */
export const KIND_LABELS = {
  chat: "Chat model",
  embedding: "Embedding model",
  other: "Speech, image or other",
} as const satisfies Record<OVHcloudAIEndpointsModelKind, string>;

/** What each kind means, for its badge's tooltip; every value is a catalog key. @i18n-keys */
export const KIND_HINTS = {
  chat: "Writes text: the platform provider can offer it to the chat and the agents.",
  embedding: "Reads text and writes none: pick it in Settings > AI and models as the embedding model of the platform provider.",
  other: "Serves speech, images or text-to-speech on its own route: the platform provider does not offer it.",
} as const satisfies Record<OVHcloudAIEndpointsModelKind, string>;

/** Only a chat model can be offered: an embedding model would become a chat default that writes nothing. */
export function isOfferable(kind: OVHcloudAIEndpointsModelKind): boolean {
  return kind === "chat";
}
