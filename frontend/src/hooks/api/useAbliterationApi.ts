// SPDX-License-Identifier: Apache-2.0

/** Abliteration console hooks (`/integrations/:id/abliteration/...`). */

import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type {
  AbliterationApiKey,
  AbliterationCostGroup,
  AbliterationCosts,
  AbliterationModel,
  AbliterationOverview,
  AbliterationPolicy,
  AbliterationProjects,
  AbliterationSpendLimit,
  AbliterationUsage,
} from "@/types";

const base = (integrationId: string) => `/integrations/${integrationId}/abliteration`;
const key = (integrationId: string, ...rest: unknown[]) => ["abliteration", integrationId, ...rest];

/** Abliteration's refusals are deliberate answers (424 / 409 / 404): retrying them only delays the message. */
const noRetryOnAnswer = (failureCount: number, error: unknown) => {
  const status = (error as { status?: number } | null)?.status;
  if (status !== undefined && status < 500) return false;
  return failureCount < 2;
};

export function useAbliterationOverview(integrationId: string, enabled = true) {
  return useQuery<AbliterationOverview>({
    queryKey: key(integrationId, "overview"),
    queryFn: () => api.get(`${base(integrationId)}/overview`),
    enabled,
    retry: noRetryOnAnswer,
  });
}

export function useAbliterationCosts(integrationId: string, days: number, groupBy: AbliterationCostGroup, enabled = true) {
  return useQuery<AbliterationCosts>({
    queryKey: key(integrationId, "costs", days, groupBy),
    queryFn: () => api.get(`${base(integrationId)}/costs?days=${days}&group_by=${groupBy}`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 5 * 60_000,
  });
}

export function useAbliterationUsage(integrationId: string, days: number, enabled = true) {
  return useQuery<AbliterationUsage>({
    queryKey: key(integrationId, "usage", days),
    queryFn: () => api.get(`${base(integrationId)}/usage?days=${days}`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 5 * 60_000,
  });
}

export function useAbliterationProjects(integrationId: string, includeArchived: boolean, enabled = true) {
  return useQuery<AbliterationProjects>({
    queryKey: key(integrationId, "projects", includeArchived),
    queryFn: () => api.get(`${base(integrationId)}/projects?include_archived=${includeArchived}`),
    enabled,
    retry: noRetryOnAnswer,
  });
}

export function useAbliterationProjectKeys(integrationId: string, projectId: string | null) {
  return useQuery<{ keys: AbliterationApiKey[]; truncated: boolean }>({
    queryKey: key(integrationId, "keys", projectId),
    queryFn: () => api.get(`${base(integrationId)}/projects/${encodeURIComponent(projectId ?? "")}/keys`),
    enabled: !!projectId,
    retry: noRetryOnAnswer,
  });
}

export function useAbliterationPolicies(integrationId: string, enabled = true) {
  return useQuery<{ policies: AbliterationPolicy[]; truncated: boolean }>({
    queryKey: key(integrationId, "policies"),
    queryFn: () => api.get(`${base(integrationId)}/policies`),
    enabled,
    retry: noRetryOnAnswer,
  });
}

export function useAbliterationModels(integrationId: string, enabled = true) {
  return useQuery<{ models: AbliterationModel[] }>({
    queryKey: key(integrationId, "models"),
    queryFn: () => api.get(`${base(integrationId)}/models`),
    enabled,
    retry: noRetryOnAnswer,
    staleTime: 5 * 60_000,
  });
}

export interface SpendLimitChange {
  /** `null`: the organization's limit; otherwise the project's. */
  projectId: string | null;
  /** `null` removes the limit. */
  amountUsd: number | null;
  alertThresholdPercent?: number | null;
}

function invalidateAccount(qc: QueryClient, integrationId: string) {
  qc.invalidateQueries({ queryKey: key(integrationId, "overview") });
  qc.invalidateQueries({ queryKey: key(integrationId, "projects") });
}

export function useSetAbliterationSpendLimit(integrationId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ projectId, amountUsd, alertThresholdPercent }: SpendLimitChange) => {
      const path = projectId
        ? `${base(integrationId)}/projects/${encodeURIComponent(projectId)}/spend-limit`
        : `${base(integrationId)}/spend-limit`;
      if (amountUsd === null) return api.delete(path);
      return api.put<AbliterationSpendLimit>(path, {
        amount_usd: amountUsd,
        alert_threshold_percent: alertThresholdPercent ?? null,
      });
    },
    onSuccess: () => invalidateAccount(qc, integrationId),
  });
}

export function useCreateAbliterationKey(integrationId: string, projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: { name: string; expires_at: string | null }) =>
      api.post<{ key: AbliterationApiKey; secret: string }>(
        `${base(integrationId)}/projects/${encodeURIComponent(projectId)}/keys`,
        data,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: key(integrationId, "keys", projectId) }),
  });
}

export function useRevokeAbliterationKey(integrationId: string, projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (keyId: string) =>
      api.delete(`${base(integrationId)}/projects/${encodeURIComponent(projectId)}/keys/${encodeURIComponent(keyId)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: key(integrationId, "keys", projectId) }),
  });
}
