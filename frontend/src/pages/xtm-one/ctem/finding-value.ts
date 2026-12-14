// SPDX-License-Identifier: Apache-2.0

/** The fields of a finding row its main value is read from (`exposure_findings.to_dict`). */
export interface FindingValueFields {
  main_value?: string | null;
  title?: string | null;
  /** The title without the `on <asset>` its source appends (#5245). */
  title_bare?: string | null;
  finding_key: string;
  /** The asset the finding sits on: the last resort when the source names nothing but its own id (#5284). */
  asset_key?: string | null;
}

/** A key built from the source's own id (`id:1418672846`, an Aikido issue id): never shown as a value (#5284). */
const SOURCE_ID_KEY = /^id:/i;

/**
 * What one finding is, its asset aside (#5242): the server's `main_value` (the CVE and version, the port and
 * service, the check), else the source's title, else its key. Never the asset name a row already shows, unless the
 * source names nothing else, and never a raw `id:<n>` key (#5284).
 */
export function findingValue(f: FindingValueFields): string {
  const candidates = [f.main_value, f.title, f.finding_key, f.asset_key];
  for (const candidate of candidates) {
    const value = (candidate ?? "").trim();
    if (value && !SOURCE_ID_KEY.test(value)) return value;
  }
  return "";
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
