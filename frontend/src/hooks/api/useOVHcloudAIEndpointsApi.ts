// SPDX-License-Identifier: Apache-2.0

/** OVHcloud AI Endpoints console hooks (`/integrations/:id/ovhcloud-ai-endpoints/...`); the feed routes are `useIntegrationFeedApi`'s. */

import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { FeedConsole } from "@/hooks/api/useIntegrationFeedApi";
import type { OVHcloudAIEndpointsModel, OVHcloudAIEndpointsOverview } from "@/types";

/** The console's path segment, also the first part of its query keys (what the feed hooks invalidate). */
export const OVHCLOUD_AI_ENDPOINTS_CONSOLE: FeedConsole = "ovhcloud-ai-endpoints";

const base = (integrationId: string) => `/integrations/${integrationId}/${OVHCLOUD_AI_ENDPOINTS_CONSOLE}`;
const key = (integrationId: string, ...rest: unknown[]) => [OVHCLOUD_AI_ENDPOINTS_CONSOLE, integrationId, ...rest];

/** OVHcloud's refusals are deliberate answers (424 / 409 / 404): retrying them only delays the message. */
const noRetryOnAnswer = (failureCount: number, error: unknown) => {
  const status = (error as { status?: number } | null)?.status;
  if (status !== undefined && status < 500) return false;
  return failureCount < 2;
};

export function useOVHcloudAIEndpointsOverview(integrationId: string, enabled = true) {
  return useQuery<OVHcloudAIEndpointsOverview>({
    queryKey: key(integrationId, "overview"),
    queryFn: () => api.get(`${base(integrationId)}/overview`),
    enabled,
    retry: noRetryOnAnswer,
  });
}

export function useOVHcloudAIEndpointsModels(integrationId: string, enabled = true) {
  return useQuery<{ models: OVHcloudAIEndpointsModel[] }>({
    queryKey: key(integrationId, "models"),
    queryFn: () => api.get(`${base(integrationId)}/models`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 5 * 60_000,
  });
}
