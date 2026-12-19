// SPDX-License-Identifier: Apache-2.0

/**
 * The one-line label the home notice shows for a work item waiting for the
 * reader (#6243). The server already builds it from the item's ask question or
 * title (backend `work_item_plain_label.py`); this guard runs again on what
 * the notice draws, so no UUID, hex id or SHA, dotted gate key, correlation
 * key or snake_case field ever reaches the screen, whatever a server or an
 * agent sent. `null` when nothing readable is left: the caller shows a
 * catalogued fallback instead, never the raw text.
 */

const UUID = /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi;
// A hex id or SHA of 7+ characters with a digit and a letter a-f, its cut tail ("a390ef58-...")
// included. Digits alone are a number or a date ("1500000", "20261218") and stay.
const HEX_ID = /\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,}\b(?:-[0-9a-f]*)*(?:\.{3}|\u2026)?/gi;
// "ctem.validation.non_readonly", "work_item.past_due", "a.b.c".
const DOTTED_KEY = /\b[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*\.[a-z0-9]*_[a-z0-9_]*\b|\b[a-z][a-z0-9_]*(?:\.[a-z0-9_]+){2,}\b/g;
// "dev:xtm-one-6242", "ux:gate:xtm-one-1".
const CORRELATION_KEY = /\b[a-z][a-z0-9_-]*:[a-z0-9][a-z0-9_:/-]*/g;
// "needs_human", "blocked_reason".
const SNAKE = /\b[a-z0-9]+(?:_[a-z0-9]+)+\b/g;
const PATTERNS = [UUID, CORRELATION_KEY, HEX_ID, DOTTED_KEY, SNAKE];

const EMPTY_BRACKETS = /[([{]\s*[,;:+/&\s]*[)\]}]/g;
const LONE_SEPARATOR = /\s+[+/&]\s+(?=[\s,;.)]|$)|(?:^|\s)[+/&](?=\s|$)/g;
const DOUBLE_PUNCT = /\s*([,;:])(?:\s*[,;:])+/g;
// Only the punctuation no locale spaces before: a French " ?" or " :" stays as written.
const SPACE_BEFORE_PUNCT = /\s+([,.)\]])/g;
// A removed token marks its place: right before punctuation it takes its
// space with it ("case <uuid>?" reads "case?"), elsewhere it leaves one space.
// A private-use character, never a control one (lint no-control-regex).
const REMOVED = "\uE000";
const REMOVED_BEFORE_PUNCT = /\s*\uE000+(?=[?!:;,.])/g;
const REMOVED_ANYWHERE = /\s*\uE000+\s*/g;

/** The longest label drawn; the row truncates on screen as well. */
export const WAITING_LABEL_MAX_CHARS = 140;

export function plainWaitingLabel(text: string | null | undefined): string | null {
  if (typeof text !== "string" || !text.trim()) return null;
  let out = text;
  for (const pattern of PATTERNS) out = out.replace(pattern, REMOVED);
  out = out.replace(REMOVED_BEFORE_PUNCT, "").replace(REMOVED_ANYWHERE, " ");
  for (let i = 0; i < 2; i += 1) {
    out = out.replace(EMPTY_BRACKETS, " ").replace(LONE_SEPARATOR, " ");
  }
  out = out
    .replace(/\s+/g, " ")
    .replace(DOUBLE_PUNCT, "$1")
    .replace(SPACE_BEFORE_PUNCT, "$1")
    .replace(/^[\s,;:\-+/&]+|[\s,;:\-+/&]+$/g, "");
  if ((out.match(/\p{L}/gu) ?? []).length < 3) return null;
  if (out.length > WAITING_LABEL_MAX_CHARS) {
    out = `${out.slice(0, WAITING_LABEL_MAX_CHARS - 1).replace(/[\s,;:-]+$/, "")}\u2026`;
  }
  return out;
}
