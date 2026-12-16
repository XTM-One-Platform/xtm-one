// SPDX-License-Identifier: Apache-2.0

/**
 * Whether an asset name is a bare identifier rather than a name a person reads (#5869).
 *
 * Inventory sources give an asset several names (#4295): a hostname, an FQDN, an IP, but also
 * machine ids (a Defender device GUID, a long hex id, a numeric agent id). The ids are kept for
 * search and export; a table that shows "other names" draws only the readable ones.
 */

// A GUID, with or without braces.
const GUID = /^\{?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}?$/i;
// A hex machine id of 12 characters or more (a short hex word such as "deadbeef" or "cafe" can be a host name).
const LONG_HEX = /^(?:0x)?[0-9a-f]{12,}$/i;
// A numeric id: digits only (an IP has dots and stays readable).
const NUMERIC = /^\d+$/;

/** Is this name a bare identifier (GUID, long hex id, numeric id) rather than a hostname, an FQDN or an IP? */
export function isBareIdentifier(name: string): boolean {
  const value = name.trim();
  if (!value) return true;
  return GUID.test(value) || LONG_HEX.test(value) || NUMERIC.test(value);
}

/** The other names of an asset a person reads: bare identifiers and blanks dropped, each name once (case folded), order kept. */
export function readableAliases(aliases: readonly string[] | null | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of aliases ?? []) {
    const name = raw.trim();
    if (isBareIdentifier(name)) continue;
    const key = name.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(name);
  }
  return out;
}
