// SPDX-License-Identifier: Apache-2.0

/**
 * The reason a save was refused for one of its HTTP headers
 * (`detail.code` `invalid_http_header`), else `null`. The sentence names the
 * header and never its value.
 */
export function invalidHeaderReason(error: unknown): string | null {
  const detail = (error as { detail?: { code?: unknown; message?: unknown } } | null)?.detail;
  return detail?.code === "invalid_http_header" && typeof detail.message === "string" ? detail.message : null;
}
