// SPDX-License-Identifier: Apache-2.0

/** Helpers of ExtraConfigValue.tsx (#5207): a stored key as words, and whether a stored value has anything to show. */

/** The stored key of the GitHub webhooks the platform manages for an integration (#2822). */
export const MANAGED_WEBHOOKS_KEY = "managed_webhooks";

/** "code_scanning_alert" -> "Code scanning alert": a stored key or event name as words, never the raw identifier. */
export function humanizeConfigKey(key: string): string {
  const words = key.replace(/[_-]+/g, " ").replace(/([a-z0-9])([A-Z])/g, "$1 $2").trim().replace(/\s+/g, " ").toLowerCase();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : key;
}

/** Whether a stored value has nothing to show: the row is hidden (Sam: empty elements hidden). */
export function isEmptyConfigValue(value: unknown): boolean {
  if (value === null || value === undefined) return true;
  if (typeof value === "string") return value.trim() === "";
  if (Array.isArray(value)) return value.every(isEmptyConfigValue);
  if (typeof value === "object") return Object.values(value as Record<string, unknown>).every(isEmptyConfigValue);
  return false;
}
