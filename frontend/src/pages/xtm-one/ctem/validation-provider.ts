// SPDX-License-Identifier: Apache-2.0

/**
 * The integration a validation reference of a case came from (#4603). The
 * `ctem_record_validation` tool takes a free provider key, so an agent writes
 * either the catalog key (`defender`, `intune`) or the integration spelled out
 * (`microsoft_defender_xdr`). Both read under the catalog's display name and
 * logo (`INTEGRATION_PROVIDER_NAMES`, `PROVIDER_LOGOS`), the ones the
 * Integrations page draws; a key the catalog does not know is shown as written.
 */
import { INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { pivotModuleOf } from "@/lib/module-pivot";

/** "Microsoft Defender XDR" and "microsoft-defender-xdr" both read "microsoft_defender_xdr". */
function slugOf(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

let bySlug: ReadonlyMap<string, string> | null = null;

/** Catalog key by the slug of its display name; the first key of a shared name wins. */
function catalogKeyBySlug(): ReadonlyMap<string, string> {
  if (!bySlug) {
    const map = new Map<string, string>();
    for (const [key, name] of Object.entries(INTEGRATION_PROVIDER_NAMES)) {
      const slug = slugOf(name);
      if (slug && !map.has(slug)) map.set(slug, key);
    }
    bySlug = map;
  }
  return bySlug;
}

const hasOwn = (key: string) => Object.prototype.hasOwnProperty.call(INTEGRATION_PROVIDER_NAMES, key);

/**
 * The catalog key of a validation provider: the key itself, a module under a
 * pre-rename key folded to its current one (`openbas` -> `openaev`), else the
 * key whose display name the written key spells; null when the catalog has none.
 */
export function validationProviderKey(raw: string | null | undefined): string | null {
  const written = (raw ?? "").trim();
  if (!written) return null;
  const module = pivotModuleOf(written);
  if (module) return module;
  const lower = written.toLowerCase();
  if (hasOwn(lower)) return lower;
  return catalogKeyBySlug().get(slugOf(written)) ?? null;
}

/** The name a validation provider is read under: the catalog's display name, else the key as written. */
export function validationProviderName(raw: string | null | undefined): string {
  const key = validationProviderKey(raw);
  return key ? INTEGRATION_PROVIDER_NAMES[key] : (raw ?? "");
}
