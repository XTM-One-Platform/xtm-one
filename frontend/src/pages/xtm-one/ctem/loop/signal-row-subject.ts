// SPDX-License-Identifier: Apache-2.0

/**
 * What a Signals list row names (#4439): a CVE gives one world signal (the vulnerability
 * published) and one inside signal per product family that runs it. Both carry the CVE id as
 * their subject, so the row adds the product family an inside signal names, and the list shows
 * the lens, else the two read as one row twice.
 */
import type { CtemSignal } from "@/hooks/api/useCtemSignalsApi";

/** The lens words, as the loop trace header draws them. @i18n-keys */
const SIGNAL_LENS_LABEL = { inside: "Inside", outside: "Outside", world: "World" } as const;

/** The English lens word of a signal (translated by the caller), the stored value when unknown. */
export function signalLensLabel(lens: string): string {
  return (SIGNAL_LENS_LABEL as Readonly<Record<string, string>>)[lens] ?? lens;
}

/**
 * The Signal type column width (#4439, UX r1 on #4449): `undefined` lets it share the free width
 * with "Signal" in a wide table, so "New vulnerability published" and "... on a running version"
 * read whole in en, fr, es and ja (B2); in a narrow table (the Lens column stepped aside, a 1080
 * window) First seen steps aside too, so Signal type keeps 200 px (the four languages' labels read
 * whole) and the Signal cell still reads the CVE and its product whole (B1).
 */
export function signalPathColumnWidth(narrow: boolean, wide: boolean): number | undefined {
  if (narrow) return 200;
  return wide ? undefined : 160;
}

/** Window widths the Signals list changes its columns at (the table is about 236 px narrower). */
export const SIGNALS_NARROW_QUERY = "(max-width: 1131px)";
export const SIGNALS_WIDE_QUERY = "(min-width: 1440px)";

/** #4514: the words a source writes for "no product", as the backend's `is_placeholder_software` reads them. */
const PLACEHOLDER_SOFTWARE_WORDS = new Set(["n/a", "na", "unknown", "unspecified", "none", "-", "*", "0", "0.0"]);

/**
 * Whether a software name names no product (#4514): every word, brackets removed, is a placeholder
 * (`n/a n/a (n/a)`, `N/A`, `unknown`, an empty name). Signals stored before the fix still carry it.
 */
export function isPlaceholderSoftware(name: string): boolean {
  return name
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .map((w) => w.replace(/^[()[\]{},;]+|[()[\]{},;]+$/g, ""))
    .every((w) => w === "" || PLACEHOLDER_SOFTWARE_WORDS.has(w));
}

/** The subject, then the product family an inside signal names: "CVE-X · dcs for windows". */
export function signalSubjectText(s: Pick<CtemSignal, "subject" | "lens" | "evidence">): string {
  const name = s.subject.label || s.subject.ref;
  const software = s.evidence?.software;
  const first = s.lens === "inside" && Array.isArray(software) ? String(software[0] ?? "").trim() : "";
  const product = isPlaceholderSoftware(first) ? "" : first;
  return product && product.toLowerCase() !== name.toLowerCase() ? `${name} · ${product}` : name;
}
