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

import { BUILT_IN_SIGNAL_SOURCE_LABEL, sourceKeys } from "@/components/ui/source-badge";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { canonicalProvider } from "@/lib/provider-key";

/**
 * The name of a signal's source: a built-in source translated (Manual), a CTEM product, else the
 * integration's own name (Aikido Security), else the free text the source was recorded with. Shared by
 * the CTEM pages and the Platform Health evidence (UX round 1 B1 on #5588). A vendor or product form
 * (`microsoft_defender_tvm`) reads the integration's name (Microsoft Defender XDR, #5629).
 */
export function signalProviderName(provider: string, t_i18n: (s: string) => string): string {
  // Several providers saw it in one pass (#4013): each by its name, never "shodan+censys".
  const keys = sourceKeys(provider);
  if (keys.length > 1) return keys.map((k) => signalProviderName(k, t_i18n)).join(", ");
  const builtIn = (BUILT_IN_SIGNAL_SOURCE_LABEL as Record<string, string>)[provider];
  if (builtIn) return t_i18n(builtIn);
  const key = canonicalProvider(provider);
  return CTEM_PRODUCT_INFO[provider]?.name ?? INTEGRATION_PROVIDER_NAMES[key] ?? provider;
}
