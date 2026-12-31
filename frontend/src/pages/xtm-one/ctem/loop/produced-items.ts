// SPDX-License-Identifier: Apache-2.0

/**
 * What a signal source produces (#7468): the word, the icon and the link of each item. The items of a source come
 * from the API (`produced_items.py`), so nothing here names a provider. One table for the source page, the Sources
 * list, its filter and the Add source dialog.
 */
import type { IconName } from "@filigran/design-system";
import type { CtemAddedSource, CtemProducedSignal } from "@/hooks/api/useCtemSignalsApi";
import { INVENTORY_PATH } from "../inventory";
import { PATH_ICON } from "./signal-sources";
import { SIGNALS_PARAMS, SIGNALS_TABLE_URL_KEY, signalsHref } from "./signals-route";

/** The signal items, in the order a source shows them. @i18n-keys */
const SIGNAL_ITEM_LABEL = {
  vulnerability: "Vulnerabilities",
  threat: "Threats",
  code_flaw: "Code flaws",
  misconfiguration: "Misconfigurations",
  exposure: "Exposures",
  attack_path: "Proven attack paths",
  secret: "Secrets",
  leaked_account: "Leaked accounts",
  risky_account: "Risky accounts",
  stale_asset: "Stale assets",
  failed_control: "Controls that stopped working",
  outdated_evidence: "Outdated evidence",
  coverage_gap: "Coverage gaps",
  third_party_event: "Third-party events",
} as const satisfies Record<string, string>;

/** The inventory items. @i18n-keys */
const INVENTORY_ITEM_LABEL = {
  assets: "Assets",
  software: "Software and packages",
  cryptography: "Cryptography",
} as const satisfies Record<string, string>;

export const PRODUCED_ITEM_LABEL = { ...SIGNAL_ITEM_LABEL, ...INVENTORY_ITEM_LABEL };
type ProducedItem = keyof typeof PRODUCED_ITEM_LABEL;

/** The icon of its trigger path; one of its own only for an item that is no path. */
const ITEM_ICON: Record<ProducedItem, IconName> = {
  vulnerability: PATH_ICON.new_vulnerability,
  threat: PATH_ICON.relevant_threat,
  code_flaw: PATH_ICON.code_flaw,
  misconfiguration: "sliders-horizontal",
  exposure: PATH_ICON.new_exposure,
  attack_path: PATH_ICON.proven_exploitable,
  secret: PATH_ICON.credential_leak,
  leaked_account: "key-square",
  risky_account: "user-lock",
  stale_asset: PATH_ICON.stale_asset,
  failed_control: PATH_ICON.mitigation_regression,
  outdated_evidence: PATH_ICON.control_decay,
  coverage_gap: PATH_ICON.blind_spot,
  third_party_event: PATH_ICON.third_party_event,
  assets: "server",
  software: "box",
  cryptography: "lock",
};

/** The word of an item; one this version does not know reads as itself. */
export function producedItemLabel(item: string): string {
  return (PRODUCED_ITEM_LABEL as Record<string, string>)[item] ?? item;
}

export function producedItemIcon(item: string): IconName {
  return (ITEM_ICON as Record<string, IconName>)[item] ?? "activity";
}

/**
 * Where an item stands: `off` can be turned on; `agent` and `other` are items the source cannot feed that only have
 * signals recorded on them, by agents or another way, so there is nothing to turn on (#7522).
 */
export type ProducedState = "on" | "off" | "agent" | "other";

/** What a tile says under its word when the source does not feed it. @i18n-keys */
export const PRODUCED_STATE_NOTE = {
  off: "Off",
  agent: "Recorded by an agent",
  other: "Recorded another way",
} as const satisfies Record<Exclude<ProducedState, "on">, string>;

/** The name of an icon the source does not feed. @i18n-keys */
export const PRODUCED_STATE_NAME = {
  off: "{item}: off",
  agent: "{item}: recorded by an agent",
  other: "{item}: recorded another way",
} as const satisfies Record<Exclude<ProducedState, "on">, string>;

export function producedState(row: Pick<CtemProducedSignal, "on"> & Partial<CtemProducedSignal>): ProducedState {
  if (row.on) return "on";
  // An API that does not say it yet: off, as before.
  if (row.can_feed !== false) return "off";
  return row.agents_30d && row.agents_30d === row.signals_30d ? "agent" : "other";
}

/** Every item of a source with its state, signals first. */
export function itemsOfSource(source: Pick<CtemAddedSource, "produces" | "inventory">): { item: string; state: ProducedState }[] {
  return [...(source.produces ?? []), ...(source.inventory ?? [])].map((row) => ({ item: row.item, state: producedState(row) }));
}

/** The signals of a provider on the paths of one item, recorded since *since* (the window of its count). */
export function producedSignalsHref(provider: string, row: Pick<CtemProducedSignal, "paths">, since: string): string {
  const params = new URLSearchParams();
  for (const path of row.paths) params.append(SIGNALS_PARAMS.path, path);
  params.set(`${SIGNALS_TABLE_URL_KEY}f_source`, provider);
  return `${signalsHref({ recordedSince: since })}&${params.toString()}`;
}

/** The inventory list an item is read in, filtered on the source; null for cryptography, listed on each asset. */
export function producedInventoryHref(provider: string, item: string): string | null {
  if (item === "assets") return `${INVENTORY_PATH}/assets?a_f_source=${encodeURIComponent(provider)}`;
  if (item === "software") return `${INVENTORY_PATH}/software?s_f_source=${encodeURIComponent(provider)}`;
  return null;
}
