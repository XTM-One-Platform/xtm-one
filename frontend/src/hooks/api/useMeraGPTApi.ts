// SPDX-License-Identifier: Apache-2.0

/** MeraGPT console hooks (`/integrations/:id/meragpt/...`); the feed routes are `useIntegrationFeedApi`'s. */

import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { MeraGPTModel, MeraGPTOverview, MeraGPTRequest } from "@/types";

const base = (integrationId: string) => `/integrations/${integrationId}/meragpt`;
const key = (integrationId: string, ...rest: unknown[]) => ["meragpt", integrationId, ...rest];

/** MeraGPT's refusals are deliberate answers (424 / 409 / 404): retrying them only delays the message. */
const noRetryOnAnswer = (failureCount: number, error: unknown) => {
  const status = (error as { status?: number } | null)?.status;
  if (status !== undefined && status < 500) return false;
  return failureCount < 2;
};

export function useMeraGPTOverview(integrationId: string, enabled = true) {
  return useQuery<MeraGPTOverview>({
    queryKey: key(integrationId, "overview"),
    queryFn: () => api.get(`${base(integrationId)}/overview`),
    enabled,
    retry: noRetryOnAnswer,
  });
}

export function useMeraGPTModels(integrationId: string, enabled = true) {
  return useQuery<{ models: MeraGPTModel[] }>({
    queryKey: key(integrationId, "models"),
    queryFn: () => api.get(`${base(integrationId)}/models`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 5 * 60_000,
  });
}

/** One request's metadata; `requestId` is checked by the caller (`isRequestId`), `null` reads nothing. */
export function useMeraGPTRequest(integrationId: string, requestId: string | null) {
  return useQuery<MeraGPTRequest>({
    queryKey: key(integrationId, "request", requestId),
    queryFn: () => api.get(`${base(integrationId)}/requests/${encodeURIComponent(requestId ?? "")}`),
    enabled: !!requestId,
    retry: noRetryOnAnswer,
    staleTime: Infinity,
  });
}
