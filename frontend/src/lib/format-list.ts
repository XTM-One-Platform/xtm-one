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
type ListType = "conjunction" | "disjunction";

type ListFormatCtor = new (
  locale: string,
  options: { style: "long"; type: ListType },
) => { format: (items: readonly string[]) => string };

export function formatList(
  items: readonly string[],
  locale: string,
  type: ListType = "conjunction",
): string {
  const ListFormat = (Intl as unknown as { ListFormat?: ListFormatCtor }).ListFormat;
  if (!ListFormat) return items.join(", ");
  try {
    return new ListFormat(locale, { style: "long", type }).format(items);
  } catch {
    return items.join(", ");
  }
}
