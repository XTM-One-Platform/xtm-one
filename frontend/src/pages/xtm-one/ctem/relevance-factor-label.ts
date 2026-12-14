// SPDX-License-Identifier: Apache-2.0

import type { CtemRelevanceFactor } from "@/hooks/api/useCtemCasesApi";

/** The six relevance factors by name (#2431), for the relevance panel and the why now (#5355). @i18n-keys */
export const RELEVANCE_FACTOR_LABEL = {
  sector: "Sector (relevance factor)",
  region: "Region (relevance factor)",
  software: "Software we run (relevance factor)",
  primary_assets: "Primary assets (relevance factor)",
  pir: "Intelligence requirement (relevance factor)",
  activity: "Recent activity (relevance factor)",
} as const satisfies Record<CtemRelevanceFactor["name"], string>;
