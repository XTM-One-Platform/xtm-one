// SPDX-License-Identifier: Apache-2.0

/**
 * Join a few names in the viewer's language ("a, b, and c", "a et b",
 * "a、b") with Intl.ListFormat, instead of a literal ", " that reads
 * as English in every locale. Falls back to ", " where the runtime has no
 * Intl.ListFormat or does not know the locale.
 *
 * `type` "disjunction" joins with "or" ("a, b, or c", "a, b ou c"): use it after a
 * negation ("has no a, b, or c"), where a conjunction reads false in fr and es.
 *
 * Intl.ListFormat is ES2021 and the frontend's tsconfig lib is ES2020, so the
 * constructor is read through a local type instead of widening the lib.
 */
interface ListFormatPart {
  type: "element" | "literal";
  value: string;
}

type ListType = "conjunction" | "disjunction";

type ListFormatCtor = new (
  locale: string,
  options: { style: "long"; type: ListType },
) => { format: (items: readonly string[]) => string; formatToParts: (items: readonly string[]) => ListFormatPart[] };

function listFormat(locale: string, type: ListType = "conjunction") {
  const ListFormat = (Intl as unknown as { ListFormat?: ListFormatCtor }).ListFormat;
  if (!ListFormat) return null;
  try {
    return new ListFormat(locale, { style: "long", type });
  } catch {
    return null;
  }
}

export function formatList(
  items: readonly string[],
  locale: string,
  type: ListType = "conjunction",
): string {
  const format = listFormat(locale, type);
  if (!format) return items.join(", ");
  try {
    return format.format(items);
  } catch {
    return items.join(", ");
  }
}

/**
 * One slot of a list joined in the viewer's language: an item, by its index in
 * the list given, or the separator text the locale puts between items.
 */
export type ListSlot = { kind: "item"; index: number } | { kind: "separator"; text: string };

/**
 * The same join as `formatList`, as slots, so a component renders each item as
 * its own element (a link, a count) and each separator as text, with no
 * separator string in the component (#5355, UX round 1 B1).
 */
export function formatListSlots(items: readonly string[], locale: string): ListSlot[] {
  const format = listFormat(locale);
  if (format) {
    try {
      let index = 0;
      return format.formatToParts(items).map((part) => (part.type === "element" ? { kind: "item", index: index++ } : { kind: "separator", text: part.value }));
    } catch {
      // fall through to the comma join
    }
  }
  return items.flatMap((_, index): ListSlot[] => (index === 0 ? [{ kind: "item", index }] : [{ kind: "separator", text: ", " }, { kind: "item", index }]));
}
