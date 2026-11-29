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

import { CTEM_PRODUCT_INFO } from "@/lib/constants";

/** The finding sources that are not a product, translated where drawn. @i18n-keys */
const BRIEFING_SOURCE_LABEL = {
  both: "Correlated",
  ctem_case: "CTEM case",
} as const;

/**
 * The catalog key (or product name) of a briefing finding's `source`
 * (`key_findings[].source` of the Exposure Briefing Analyst): a product
 * resolves to its name, `both` and `ctem_case` (#3039) to a catalog label,
 * anything else to its raw value. Callers translate it with `t_i18n`.
 */
export function briefingSourceLabel(source: string): string {
  if (source === "both" || source === "ctem_case") return BRIEFING_SOURCE_LABEL[source];
  return CTEM_PRODUCT_INFO[source]?.name ?? source;
}
