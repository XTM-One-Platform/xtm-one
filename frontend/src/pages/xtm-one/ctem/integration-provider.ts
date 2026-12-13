// SPDX-License-Identifier: Apache-2.0

/**
 * The integration provider a CTEM event names by its system ("Microsoft Defender XDR", "Jira (ticketing)"),
 * so the shared integration chip draws its logo (Sam, 13 Dec 2026). Read from the platform's own provider
 * catalog (`INTEGRATION_PROVIDER_NAMES`, `PROVIDER_LOGOS`): no vendor list lives in the CTEM pages.
 */
import { INTEGRATION_PROVIDER_NAMES, PROVIDER_LOGOS } from "@/lib/constants";

function normalised(text: string): string {
  return text.toLowerCase().replace(/\([^)]*\)/g, " ").replace(/[^a-z0-9]+/g, " ").trim();
}

/** Display names with a logo, longest first, so "Microsoft Defender XDR" wins over "Microsoft". */
const BY_NAME: readonly (readonly [string, string])[] = Object.entries(INTEGRATION_PROVIDER_NAMES)
  .filter(([provider]) => Boolean(PROVIDER_LOGOS[provider]))
  .map(([provider, name]) => [normalised(name), provider] as const)
  .filter(([name]) => name !== "")
  .sort((a, b) => b[0].length - a[0].length);

/**
 * The provider key of a system name: an exact provider key ("defender"), else the provider whose display
 * name the system starts with or equals, longest name first. Null when none matches (the generic mark).
 */
export function providerOfSystem(system: string | null | undefined): string | null {
  const text = normalised(system ?? "");
  if (!text) return null;
  const key = text.replace(/ /g, "_");
  if (PROVIDER_LOGOS[key]) return key;
  for (const [name, provider] of BY_NAME) {
    if (text === name || text.startsWith(`${name} `)) return provider;
  }
  return null;
}
