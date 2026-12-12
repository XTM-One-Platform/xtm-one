// SPDX-License-Identifier: Apache-2.0

/** The fields of a finding row its main value is read from (`exposure_findings.to_dict`). */
export interface FindingValueFields {
  main_value?: string | null;
  title?: string | null;
  finding_key: string;
}

/**
 * What one finding is, its asset aside (#5242): the server's `main_value` (the CVE and version, the port and
 * service, the check), else the source's title, else its key. Never the asset name a row already shows.
 */
export function findingValue(f: FindingValueFields): string {
  return (f.main_value ?? "").trim() || (f.title ?? "").trim() || f.finding_key;
}
