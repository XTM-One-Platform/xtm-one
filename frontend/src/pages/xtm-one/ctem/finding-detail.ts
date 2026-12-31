// SPDX-License-Identifier: Apache-2.0

/**
 * The facts of one exposure finding as its detail dialog lists them (#5293), the pure half of `FindingDetailDialog`:
 * every field the row carries (`exposure_findings.to_dict`), in reading order, an empty one left out (Sam's rule: no
 * empty element). The words are catalog keys; the values are the row's own, never a raw id as text.
 */

/** Every field of a finding row the dialog may show; each list answers the subset it has. */
export interface FindingDetailFields {
  id: string;
  source_provider: string;
  finding_key: string;
  main_value?: string | null;
  title?: string | null;
  title_bare?: string | null;
  kind: string;
  severity?: string | null;
  state: string;
  cvss?: number | null;
  epss?: number | null;
  kev?: boolean | null;
  fix_available?: boolean | null;
  installed_version?: string | null;
  fixed_version?: string | null;
  software_vendor?: string | null;
  software_product?: string | null;
  /** #5293: a package's ecosystem (`npm`, `pip`) and Package URL, when its source names them. */
  software_ecosystem?: string | null;
  software_purl?: string | null;
  /** The software it hits as the server names it, readable (`Google Chrome`); null: none named. */
  software?: string | null;
  cwes?: string[] | null;
  source_link?: string | null;
  /** #7485: where it opens at its source, and what that page is; null when no address is reliable. */
  source_page?: { url: string; opens: "record" | "device" } | null;
  identity_keys?: string[] | null;
  trigger_path?: string | null;
  first_seen_at?: string | null;
  last_seen_at?: string | null;
  fixed_at?: string | null;
  /** When it left the open state, whatever it ended in (#6858). */
  ended_at?: string | null;
  asset_key?: string | null;
  asset_id?: string | null;
  asset_name?: string | null;
  case?: { id: string; title: string; state: string } | null;
  /** #5596: every case its signals joined, when the read carries it (the finding page). */
  cases?: { id: string; title: string; state: string }[] | null;
}

const CVE = /^CVE-\d{4}-\d{4,}$/i;
const GHSA = /^GHSA(-[23456789cfghjmpqrvwx]{4}){3}$/i;

/** The public record of a CVE or GitHub advisory key, else null. */
export function advisoryHref(key: string): string | null {
  const k = key.trim();
  if (CVE.test(k)) return `https://www.cve.org/CVERecord?id=${encodeURIComponent(k.toUpperCase())}`;
  if (GHSA.test(k)) return `https://github.com/advisories/${encodeURIComponent(k)}`;
  return null;
}

/** A link the dialog may follow: http(s) only, never a script or a relative path the source wrote. */
export function safeHref(link: string | null | undefined): string | null {
  const value = (link ?? "").trim();
  return /^https?:\/\//i.test(value) ? value : null;
}

/**
 * The software line of a finding: the server's readable name (`Google Chrome` for Defender's `google` / `chrome`),
 * else vendor and product, the vendor dropped when the product already starts with it.
 */
export function softwareName(f: Pick<FindingDetailFields, "software" | "software_vendor" | "software_product">): string {
  const named = (f.software ?? "").trim();
  if (named) return named;
  const product = (f.software_product ?? "").trim();
  const vendor = (f.software_vendor ?? "").trim();
  if (!product) return "";
  if (!vendor || product.toLowerCase().startsWith(vendor.toLowerCase())) return product;
  return `${vendor} ${product}`;
}

/** A number with at most two decimals, or empty for none. */
export function scoreText(value: number | null | undefined, digits = 1): string {
  return typeof value === "number" && Number.isFinite(value) ? value.toFixed(digits) : "";
}

/** The identity keys worth showing: deduplicated, the asset key itself left out (the Asset fact names it). */
export function identityKeys(f: Pick<FindingDetailFields, "identity_keys" | "asset_key">): string[] {
  const asset = (f.asset_key ?? "").trim().toLowerCase();
  const out: string[] = [];
  for (const raw of f.identity_keys ?? []) {
    const key = String(raw ?? "").trim();
    if (key && key.toLowerCase() !== asset && !out.some((k) => k.toLowerCase() === key.toLowerCase())) out.push(key);
  }
  return out;
}
