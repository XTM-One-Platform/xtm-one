// SPDX-License-Identifier: Apache-2.0

/** AI Gateway usage hooks (`/integrations/:id/ai-gateway-usage/...`). */

import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { GatewayModel, GatewayUsage, GatewayUsageOverview, GatewayUsageScope } from "@/types";

const base = (integrationId: string) => `/integrations/${integrationId}/ai-gateway-usage`;
const key = (integrationId: string, ...rest: unknown[]) => ["ai-gateway-usage", integrationId, ...rest];

/** The gateway's refusals are deliberate answers (424 / 409 / 403): retrying them only delays the message. */
const noRetryOnAnswer = (failureCount: number, error: unknown) => {
  const status = (error as { status?: number } | null)?.status;
  if (status !== undefined && status < 500) return false;
  return failureCount < 2;
};

export function useGatewayUsageOverview(integrationId: string, enabled = true) {
  return useQuery<GatewayUsageOverview>({
    queryKey: key(integrationId, "overview"),
    queryFn: () => api.get(`${base(integrationId)}/overview`),
    enabled,
    retry: noRetryOnAnswer,
  });
}

export function useGatewayUsage(integrationId: string, scope: GatewayUsageScope, days: number, enabled = true) {
  return useQuery<GatewayUsage>({
    queryKey: key(integrationId, "usage", scope, days),
    queryFn: () => api.get(`${base(integrationId)}/usage?scope=${scope}&days=${days}`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 60_000,
  });
}

export function useGatewayModels(integrationId: string, enabled = true) {
  return useQuery<{ models: GatewayModel[] }>({
    queryKey: key(integrationId, "models"),
    queryFn: () => api.get(`${base(integrationId)}/models`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 5 * 60_000,
  });
}
