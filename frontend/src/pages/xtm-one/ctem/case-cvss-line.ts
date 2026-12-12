// SPDX-License-Identifier: Apache-2.0

/**
 * The CVSS cell of a case table (#4442): the score and the CVSS version that gave it.
 * The Max CVSS card line (source, EPSS) left with the card (#5128): the case header
 * draws its CVSS tile from ctem/case-why.ts.
 */
import { formatCount } from "@/lib/number-format";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** A CVSS cell of a table (#4442): "8.4 (v4)" when the row names the version, "8.4" when not, null with no score. */
export function cvssCellText(score: number | null | undefined, version: string | null | undefined, locale: string, t_i18n: Translate): string | null {
  if (score == null) return null;
  const value = formatCount(locale, score);
  return version ? t_i18n("{score} (v{version})", { score: value, version }) : value;
}
