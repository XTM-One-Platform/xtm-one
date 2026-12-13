// SPDX-License-Identifier: Apache-2.0

/** The fields of a finding row its main value is read from (`exposure_findings.to_dict`). */
export interface FindingValueFields {
  main_value?: string | null;
  title?: string | null;
  /** The title without the `on <asset>` its source appends (#5245). */
  title_bare?: string | null;
  finding_key: string;
}

/**
 * What one finding is, its asset aside (#5242): the server's `main_value` (the CVE and version, the port and
 * service, the check), else the source's title, else its key. Never the asset name a row already shows.
 */
export function findingValue(f: FindingValueFields): string {
  return (f.main_value ?? "").trim() || (f.title ?? "").trim() || f.finding_key;
}

/**
 * The caption under the main value (#5245): the source's title without the asset it ends on, or nothing when it
 * adds nothing to the value (a port title repeats it, a secret value already starts with its type).
 */
export function findingCaption(f: FindingValueFields): string {
  const caption = (f.title_bare ?? f.title ?? "").trim();
  const value = findingValue(f);
  if (!caption) return "";
  const a = caption.toLowerCase();
  const b = value.toLowerCase();
  return a.includes(b) || b.includes(a) ? "" : caption;
}
