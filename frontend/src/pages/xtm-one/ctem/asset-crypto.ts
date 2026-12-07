// SPDX-License-Identifier: Apache-2.0

/** Labels and helpers of an asset's cryptographic components (#3976 slice 5), shared by the section and its tests. */
import type { HotTone } from "@/components/ui/tone-badge";
import type { AssetCryptoComponent, QuantumVerdict } from "@/hooks/api/useOrganizationAssetsApi";

/** The label of each quantum verdict. @i18n-keys */
export const QUANTUM_VERDICT_LABEL = {
  yes: "Quantum-vulnerable",
  no: "Quantum-safe",
  unknown: "Not known",
} as const satisfies Record<QuantumVerdict, string>;

export const QUANTUM_VERDICT_TONE: Record<QuantumVerdict, HotTone> = { yes: "red", no: "green", unknown: "neutral" };

/** The label of each kind of component. @i18n-keys */
export const CRYPTO_KIND_LABEL = {
  algorithm: "Algorithm",
  certificate: "Certificate",
  protocol: "Protocol",
  key: "Key",
} as const satisfies Record<AssetCryptoComponent["kind"], string>;

/** The verdicts, the most urgent first: the server's own order (ctem_crypto_store._order). */
export const VERDICT_ORDER: readonly QuantumVerdict[] = ["yes", "unknown", "no"];

/** The component as a person reads it: its name, with the key size when the source states one. */
export function componentName(c: AssetCryptoComponent): string {
  return c.key_size ? `${c.name} (${c.key_size})` : c.name;
}
