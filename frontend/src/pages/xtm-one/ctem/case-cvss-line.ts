// SPDX-License-Identifier: Apache-2.0

/**
 * The line under the Max CVSS card of a case (#4442): which CVSS version gave the
 * score and where it was read (OpenCTI or the advisory), then the case's highest EPSS
 * as a percentage. A part the case does not carry is left out, never guessed.
 */
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { exactPercent, formatCount } from "@/lib/number-format";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** The scoring sentence by source, with and without a known version. @i18n-keys */
const CVSS_SOURCE_TEXT = {
  opencti: { versioned: "CVSS v{version} (OpenCTI)", plain: "CVSS (OpenCTI)" },
  advisory: { versioned: "CVSS v{version} (advisory)", plain: "CVSS (advisory)" },
} as const;

/** "CVSS v4 (OpenCTI)", or null when the case names no source for its max CVSS. */
export function cvssSourceText(
  kase: Pick<CtemCaseSummary, "max_cvss_version" | "max_cvss_source">,
  t_i18n: Translate,
): string | null {
  const source = kase.max_cvss_source;
  if (source !== "opencti" && source !== "advisory") return null;
  const text = CVSS_SOURCE_TEXT[source];
  return kase.max_cvss_version ? t_i18n(text.versioned, { version: kase.max_cvss_version }) : t_i18n(text.plain);
}

/** A CVSS cell of a table (#4442): "8.4 (v4)" when the row names the version, "8.4" when not, null with no score. */
export function cvssCellText(score: number | null | undefined, version: string | null | undefined, locale: string, t_i18n: Translate): string | null {
  if (score == null) return null;
  const value = formatCount(locale, score);
  return version ? t_i18n("{score} (v{version})", { score: value, version }) : value;
}

/** "{line}, EPSS 94%" when the case carries an EPSS, else the line as it is. */
export function withEpss(line: string, maxEpss: number | null | undefined, locale: string, t_i18n: Translate): string {
  if (maxEpss == null) return line;
  // To one decimal: most EPSS are under 1%, which a whole percent would draw as 0%.
  return t_i18n("{line}, EPSS {epss}", { line, epss: exactPercent(locale, maxEpss) });
}
