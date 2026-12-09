// SPDX-License-Identifier: Apache-2.0

/**
 * The line under the Max CVSS card of a case (#4442): which CVSS version gave the
 * score and where it was read (OpenCTI or the advisory), then the case's highest EPSS
 * as a percentage. A part the case does not carry is left out, never guessed.
 */
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { exactPercent } from "@/lib/number-format";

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

/** "{line}, EPSS 94%" when the case carries an EPSS, else the line as it is. */
export function withEpss(line: string, maxEpss: number | null | undefined, locale: string, t_i18n: Translate): string {
  if (maxEpss == null) return line;
  // To one decimal: most EPSS are under 1%, which a whole percent would draw as 0%.
  return t_i18n("{line}, EPSS {epss}", { line, epss: exactPercent(locale, maxEpss) });
}
