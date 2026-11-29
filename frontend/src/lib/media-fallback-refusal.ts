// SPDX-License-Identifier: Apache-2.0

/**
 * The coded 422 a Settings save answers when a media fallback cannot serve
 * (backend `media_fallback_settings.REFUSAL_CODES`, #3020): `{code, kind,
 * field, message, model?, provider?}`. The Media section words it under the
 * Fallback model field, so the global error toast stays quiet for it.
 */

export type MediaFallbackRefusal = { code: string; kind?: string; message?: string; model?: string; provider?: string };

const REFUSAL_CODES = new Set([
  "fallback_provider_invalid",
  "fallback_provider_required",
  "fallback_provider_missing",
  "fallback_list_failed",
  "fallback_is_default",
  "fallback_not_listed",
]);

/** The refusal an API error carries, or `null` when it is not a media fallback refusal. */
export function mediaFallbackRefusalOf(error: unknown): MediaFallbackRefusal | null {
  const detail = (error as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return null;
  const code = (detail as { code?: unknown }).code;
  return typeof code === "string" && REFUSAL_CODES.has(code) ? (detail as MediaFallbackRefusal) : null;
}

/** A save refused on a media fallback: said under its field, never in the global toast. */
export function isMediaFallbackRefusal(error: unknown): boolean {
  return mediaFallbackRefusalOf(error) !== null;
}
