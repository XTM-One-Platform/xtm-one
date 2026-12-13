// SPDX-License-Identifier: Apache-2.0

/**
 * The render guard of the case header texts (#5284, Sam 13 Dec 2026: "It's bad having IDs and plain
 * text not correctly formatted in the header").
 *
 * The why line, the next check and the agent read are written by the loop's agents; a case written
 * before #5284 (or by a model that slipped) can carry a UUID, an 8-hex id prefix, a tool name or a
 * long host list. Whatever the value holds, the header draws it through this guard:
 *
 * - no UUID, no "(case <id>)", no "CTEM <hex>:" lead, no bare 8+ hex id;
 * - no internal step of the loop ("collect the task result", a snake_case tool name): the step is
 *   dropped, the date stays;
 * - a list of more than three names is cut to the first two and "N more" (the full text stays in the
 *   tooltip of the truncated line).
 *
 * The server applies the same rules when it writes and reads these texts
 * (`app/services/ctem_case_header_text.py`); this guard covers the values already stored.
 */

const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;
/** "(case <id>)", "(id <id>)", "[<id>]" once the id is gone: an empty bracket left behind. */
const EMPTY_BRACKET = /\s*[([]\s*(?:case|id|ref)?\s*:?\s*[)\]]/gi;
/** "CTEM e68b82dc: ", "CTEM threat package - " leads: an internal label before the real subject. */
const INTERNAL_LEAD = /^\s*CTEM(?:\s+threat\s+package)?(?:\s+[0-9a-f]{6,})?\s*[:\-–—]\s*/i;
/** A bare hex id (8 hex or more, holding a digit and a letter), the shape of an id prefix. */
const HEX_ID = /\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b/gi;
/** A tool or field name (snake_case with at least one underscore): internal, never shown. */
const SNAKE = /\b[a-z]+(?:_[a-z0-9]+)+\b/;
/** The internal steps of the loop a reminder or a read may carry. */
const INTERNAL_STEPS: readonly RegExp[] = [/^collect the task results?\b/i, /^record (?:it|the result)\b/i, /^re-?arm\b/i];
/** More than three names in a row is a list to cut. */
const LIST_MIN = 4;

/** A comma list of names (single words, host or product names); cut only from LIST_MIN names. */
const NAME_LIST = /\b[\w.-]+(?:,\s+[\w.-]+){2,}(?:,?\s+and\s+[\w.-]+)?/g;

/** The text with every id and internal lead removed, the whitespace collapsed. Empty when nothing is left. */
export function cleanHeaderText(value: string | null | undefined): string {
  let text = String(value ?? "");
  text = text.replace(UUID, "").replace(HEX_ID, "");
  text = text.replace(EMPTY_BRACKET, "");
  text = text.replace(INTERNAL_LEAD, "");
  text = text.replace(/\s+([,.:;])/g, "$1").replace(/\s{2,}/g, " ").trim();
  return text.replace(/^[\s,:;.\-–—]+|[\s,:;\-–—]+$/g, "");
}

/** True when the text is an internal step of the loop (a tool name, "collect the task result"): never drawn. */
export function isInternalStep(value: string): boolean {
  const text = value.trim();
  return text.length === 0 || SNAKE.test(text) || INTERNAL_STEPS.some((re) => re.test(text));
}

/** A bracketed list of names: "(Rejetto HFS, Ivanti Connect Secure, Openfire, ...)", names of several words included. */
const BRACKET_LIST = /\(([^()]*?(?:,[^()]*?){3,})\)/g;

/** Each list of more than three names cut to "a, b and N more", in the viewer's words. */
export function shortenNameLists(text: string, more: (count: number) => string): string {
  const bracketed = text.replace(BRACKET_LIST, (whole, inner: string) => {
    const names = inner.split(/,\s*|,?\s+and\s+/).map((name) => name.trim()).filter((name) => name.length > 0);
    if (names.length < LIST_MIN) return whole;
    return `(${names.slice(0, 2).join(", ")} ${more(names.length - 2)})`;
  });
  return bracketed.replace(NAME_LIST, (whole) => {
    const names = whole.split(/,\s+|,?\s+and\s+/).filter((name) => name.length > 0);
    if (names.length < LIST_MIN) return whole;
    return `${names.slice(0, 2).join(", ")} ${more(names.length - 2)}`;
  });
}

/**
 * A header text ready to draw: cleaned, an internal step dropped (null), long name lists cut.
 * `more(n)` says "and n more" in the viewer's language.
 */
export function headerText(value: string | null | undefined, more: (count: number) => string): string | null {
  const clean = headerFullText(value);
  return clean === null ? null : shortenNameLists(clean, more);
}

/**
 * The same header text with no list cut: what the tooltip of a cut line names whole (UX r1 B1 on #5289).
 * Cleaned and an internal step dropped (null), as `headerText`.
 */
export function headerFullText(value: string | null | undefined): string | null {
  const clean = cleanHeaderText(value);
  if (!clean || isInternalStep(clean)) return null;
  return clean;
}
