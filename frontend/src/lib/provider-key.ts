/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

import { INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";

/**
 * The integration key a written provider string stands for (#5629), the frontend twin of the backend's
 * `ctem_signal_sources.signal_provider_key` (#5161): an agent, a listener or an older build may write a
 * provider as a vendor or product form (`microsoft_defender_tvm`, `ms-defender`, "Microsoft Defender
 * Vulnerability Management"), and every place a source is drawn reads it under the configured
 * integration's own name and logo ("Microsoft Defender XDR"), never the raw string.
 */

/** Product short names that hold none of their key's words (kept in step with `SIGNAL_PROVIDER_ALIASES`). */
const PROVIDER_ALIASES: Readonly<Record<string, string>> = {
  mde: "defender",
  mdatp: "defender",
  falcon: "crowdstrike",
  insightvm: "rapid7",
  aad: "entra",
};

/**
 * Catalog keys that name a vendor's umbrella, never one product: a word run of one of them alone never
 * resolves a written provider (`microsoft_defender_tvm` is Defender, not "Microsoft").
 */
const UMBRELLA_KEYS: ReadonlySet<string> = new Set(["microsoft", "google", "x", "flow", "openapi"]);

const hasOwn = (key: string) => Object.prototype.hasOwnProperty.call(INTEGRATION_PROVIDER_NAMES, key);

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

function knownKey(candidate: string, single: boolean): string | null {
  const alias = Object.prototype.hasOwnProperty.call(PROVIDER_ALIASES, candidate) ? PROVIDER_ALIASES[candidate] : "";
  const key = hasOwn(candidate) ? candidate : alias;
  if (!key || !hasOwn(key)) return null;
  return single && UMBRELLA_KEYS.has(key) ? null : key;
}

/**
 * The catalog key a written provider names, null when none: the key itself, the key whose display name
 * the string spells, an alias, else the longest run of its words that spells a key, with or without the
 * separator. Pure; a joined source (`shodan+censys`) is split by the caller.
 */
export function providerKey(raw: string | null | undefined): string | null {
  const written = (raw ?? "").trim();
  if (!written) return null;
  const lower = written.toLowerCase();
  if (hasOwn(lower)) return lower;
  const slug = slugOf(written);
  const named = catalogKeyBySlug().get(slug);
  if (named) return named;
  const words = slug.split("_").filter(Boolean);
  for (let size = words.length; size > 0; size -= 1) {
    for (let start = 0; start + size <= words.length; start += 1) {
      const run = words.slice(start, start + size);
      for (const candidate of [run.join("_"), run.join("")]) {
        const key = knownKey(candidate, size === 1);
        if (key) return key;
      }
    }
  }
  return null;
}

/** The key a written provider is drawn under: its catalog key, else the string as written. */
export function canonicalProvider(raw: string): string {
  return providerKey(raw) ?? raw;
}
