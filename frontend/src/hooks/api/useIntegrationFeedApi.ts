// SPDX-License-Identifier: Apache-2.0

/**
 * The platform LLM provider an integration feeds, for any console that serves
 * the feed routes (`/integrations/:id/<console>/llm-provider`): create it from
 * a selection of models or adopt one made in Settings, pick its models, unlink
 * it. `console` is the console's path segment and the first part of its query
 * keys (`["<console>", integrationId, "overview"]`).
 */

import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { MODEL_ANNOUNCEMENTS_QUERY_KEY } from "@/hooks/api/useSettingsApi";
import { syncFlowNodeCatalog } from "@/lib/flow-node-catalog";
import type { LinkIntegrationProviderRequest, LLMProvider } from "@/types";

/** The consoles that serve the feed routes. */
export type FeedConsole = "abliteration" | "meragpt" | "ovhcloud-ai-endpoints";

const base = (console: FeedConsole, integrationId: string) => `/integrations/${integrationId}/${console}/llm-provider`;

/** A provider edit changes what every model picker offers: the same caches as Settings' provider edits. */
function invalidateProviders(qc: QueryClient, console: FeedConsole, integrationId: string) {
  qc.invalidateQueries({ queryKey: [console, integrationId, "overview"] });
  qc.invalidateQueries({ queryKey: ["llm-providers"] });
  qc.invalidateQueries({ queryKey: ["available-models"] });
  qc.invalidateQueries({ queryKey: ["available-embedding-models"] });
  qc.invalidateQueries({ queryKey: ["available-image-models"] });
  qc.invalidateQueries({ queryKey: ["general-assistant-config"] });
  qc.invalidateQueries({ queryKey: MODEL_ANNOUNCEMENTS_QUERY_KEY });
  syncFlowNodeCatalog(qc);
}

export function useLinkIntegrationProvider(console: FeedConsole, integrationId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: LinkIntegrationProviderRequest) => api.post<LLMProvider>(base(console, integrationId), data),
    onSuccess: () => invalidateProviders(qc, console, integrationId),
  });
}

export function useUpdateIntegrationProviderModels(console: FeedConsole, integrationId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ configId, ...data }: { configId: string; available_models: string[]; default_model?: string | null }) =>
      api.put<LLMProvider>(`${base(console, integrationId)}/${configId}/models`, data),
    onSuccess: () => invalidateProviders(qc, console, integrationId),
  });
}

export function useUnlinkIntegrationProvider(console: FeedConsole, integrationId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (configId: string) => api.delete(`${base(console, integrationId)}/${configId}`),
    onSuccess: () => invalidateProviders(qc, console, integrationId),
  });
}
