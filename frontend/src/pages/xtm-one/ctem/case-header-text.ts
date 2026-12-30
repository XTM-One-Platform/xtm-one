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
 * - no internal step of the loop ("collect the task result"): the step is dropped, the date stays;
 * - a verdict or a state in words ("not exposed"); a sentence naming a tool or a field dropped whole,
 *   never cut inside, since the rest could say the opposite (#6700);
 * - a list of more than three names is cut to the first two and "N more" (the full text stays in the
 *   tooltip of the truncated line).
 *
 * The server applies the same rules when it writes and reads these texts
 * (`app/services/ctem/core/case_header_text.py`), both held to `tests_e2e/fixtures/case-header-texts.json`;
 * this guard covers the values already stored.
 */

const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;
/** "(case <id>)", "(id <id>)", "[<id>]" once the id is gone: an empty bracket left behind. */
const EMPTY_BRACKET = /\s*[([]\s*(?:case|id|ref)?\s*:?\s*[)\]]/gi;
/** "CTEM e68b82dc: ", "CTEM threat package - " leads: an internal label before the real subject. */
const INTERNAL_LEAD = /^\s*CTEM(?:\s+threat\s+package)?(?:\s+[0-9a-f]{6,})?\s*[:\-–—]\s*/i;
/** A bare hex id (8 hex or more, holding a digit and a letter), the shape of an id prefix. */
const HEX_ID = /\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b/gi;
/** A code word: a tool or field name (snake_case with at least one underscore): internal, never shown. */
const SNAKE = /\b[a-z]+(?:_[a-z0-9]+)+\b/;
/** The VALUES of the loop, written in words ("not exposed"); every other code word is a tool or a field (#6700). */
export const VALUE_WORDS: readonly string[] = [
  "accepted_risk",
  "case_opened",
  "closed_at_source",
  "closed_by_decision",
  "in_progress",
  "mitigated_watching",
  "not_affected",
  "not_exposed",
  "not_relevant",
  "to_validate",
  "waiting_decision",
];
const VALUE = new RegExp(`\`?\\b(${VALUE_WORDS.join("|")})\\b\`?`, "gi");
/** The internal steps of the loop a reminder or a read may carry. */
const INTERNAL_STEPS: readonly RegExp[] = [/^collect the task results?\b/i, /^record (?:it|the result)\b/i, /^re-?arm\b/i];
/** The end of a sentence: its mark, then a capital letter or a step number. */
const SENTENCE_END = /([.!?]["')\]]?)\s+(?=["'([]?\p{Lu}|\d{1,2}[.)]\s)/gu;
const ABBREVIATIONS: ReadonlySet<string> = new Set(["e.g", "i.e", "vs", "etc", "approx", "no", "inc", "ltd", "corp", "cf"]);
/** The words by which a sentence restricts another one (English, French, Spanish, German). */
const RESTRICTS =
  /\b(?:unless|except|only|instead|but|however|not|no|never|cannot|don't|before|first|until|while|sauf|jamais|pas|seulement|uniquement|mais|avant|tant|salvo|nunca|solo|pero|antes|hasta|nicht|nie|nur|aber|bevor|erst|bis)\b/i;
const EDGE = /^[\s,:;.\-–—]+|[\s,:;.\-–—]+$/g;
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
  text = text.replace(/\s+([,.:;])/g, "$1").replace(/\s+/g, " ");
  return text.trim().replace(/^[\s,:;.\-–—]+|[\s,:;\-–—]+$/g, "");
}

/**
 * Where each sentence of the text ends, the last one included. A sentence ends on ".", "!" or "?" before a
 * capital letter or a step number; when unsure it goes on, since a cut inside a sentence can reverse it.
 */
function sentenceEnds(text: string): number[] {
  const ends: number[] = [];
  let start = 0;
  for (const mark of text.matchAll(SENTENCE_END)) {
    const words = text.slice(start, mark.index).split(" ").filter(Boolean);
    const last = (words[words.length - 1] ?? "").replace(/^[(["']+/, "").toLowerCase();
    if (mark[0].startsWith(".") && (ABBREVIATIONS.has(last) || (/^\d+$/.test(last) && words.length === 1))) continue;
    ends.push(mark.index + mark[1].length);
    start = mark.index + mark[0].length;
  }
  if (text.slice(start).trim()) ends.push(text.length);
  return ends;
}

/**
 * The sentences a person can read, up to the first one naming a tool or a field: that one goes whole, with
 * what follows it (a later step may depend on its result). When it restricts what precedes it, nothing is
 * left: a wrong instruction is worse than a missing one (#6700).
 */
function readable(text: string): string {
  let start = 0;
  for (const end of sentenceEnds(text)) {
    const sentence = text.slice(start, end);
    if (SNAKE.test(sentence)) return RESTRICTS.test(sentence) ? "" : text.slice(0, start);
    start = end;
  }
  return text;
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
    // A full stop after the last name ends the sentence, not the name: it stays before the next one (#7377).
    return `${names.slice(0, 2).join(", ")} ${more(names.length - 2)}${whole.endsWith(".") ? "." : ""}`;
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
 * A value of the loop is written in words, a sentence naming a tool or a field is dropped whole, an
 * internal step is null, as `headerText` (`header_text` on the server).
 */
export function headerFullText(value: string | null | undefined): string | null {
  const clean = cleanHeaderText(value).replace(VALUE, (_whole, word: string) => word.replace(/_/g, " "));
  if (INTERNAL_STEPS.some((re) => re.test(clean))) return null;
  return readable(clean).replace(EDGE, "") || null;
}
