// SPDX-License-Identifier: Apache-2.0

/**
 * The integration a validation reference of a case came from (#4603). The
 * `ctem_record_validation` tool takes a free provider key, so an agent writes
 * the catalog key (`defender`, `intune`), the integration spelled out
 * (`microsoft_defender_xdr`) or a vendor or product form
 * (`microsoft_defender_tvm`, `mde`, #5629). Each reads under the catalog's
 * display name and logo (`INTEGRATION_PROVIDER_NAMES`, `PROVIDER_LOGOS`), the
 * ones the Integrations page draws, through the shared `providerKey`; a key the
 * catalog does not know is shown as written.
 */
import { INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { pivotModuleOf } from "@/lib/module-pivot";
import { providerKey } from "@/lib/provider-key";

/**
 * The catalog key of a validation provider: the module or catalog key itself,
 * else the key the written string names (display name, alias or word run); null
 * when the catalog has none.
 */
export function validationProviderKey(raw: string | null | undefined): string | null {
  const written = (raw ?? "").trim();
  if (!written) return null;
  return pivotModuleOf(written) ?? providerKey(written);
}

/** The name a validation provider is read under: the catalog's display name, else the key as written. */
export function validationProviderName(raw: string | null | undefined): string {
  const key = validationProviderKey(raw);
  return key ? INTEGRATION_PROVIDER_NAMES[key] : (raw ?? "");
}
