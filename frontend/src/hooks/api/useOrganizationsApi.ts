// SPDX-License-Identifier: Apache-2.0

/**
 * Organizations (#9157, slice M2): the primary organization and the tracked
 * ones (providers, customers, partners, subsidiaries). The list is read by
 * every signed-in user; add, edit and archive are for administrators. A
 * tracked organization starts with monitoring off; an administrator turns it
 * on, alone or several at once, and links the primary assets that depend on it
 * (#7464, dev-docs/ctem-fleets.md section 9.7).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { CtemPlatformSourceReasonCode } from "@/hooks/api/useCtemSignalsApi";
import { api } from "@/lib/api";

export type OrganizationRelationship = "provider" | "customer" | "partner" | "subsidiary";
export type OrganizationCriticality = "low" | "medium" | "high" | "critical";

export interface Organization {
  id: string;
  name: string;
  role: "primary" | "tracked";
  relationship: OrganizationRelationship | null;
  criticality: OrganizationCriticality;
  opencti_organization_id: string | null;
  monitoring: string;
  created_at: string;
  archived_at: string | null;
}

export interface OrganizationInput {
  name: string;
  relationship: OrganizationRelationship;
  criticality: OrganizationCriticality;
  opencti_organization_id: string | null;
}

const KEY = ["organizations"] as const;

/** An OpenCTI Organization an administrator links a tracked organization to (slice M3, GET /organizations/opencti-identities). */
export interface OpenCtiIdentity {
  id: string;
  name: string;
  aliases: string[];
  organization_type: string | null;
}

/**
 * The connected OpenCTI's Organizations matching *search* by name or alias
 * (administrators). Nothing is asked before a character is typed; an OpenCTI
 * that is not connected or does not answer is the query's error (409), shown
 * on the picker's own line: it never throws to the page's error boundary
 * (the app's queries throw by default, main.tsx), so the drawer and what was
 * typed stay (UX round 1 B1 of #9443).
 */
export function useOpenCtiIdentities(search: string, enabled: boolean) {
  const query = search.trim();
  return useQuery<OpenCtiIdentity[]>({
    queryKey: [...KEY, "opencti-identities", query],
    queryFn: () => api.get(`/organizations/opencti-identities?search=${encodeURIComponent(query)}`),
    enabled: enabled && query.length > 0,
    retry: false,
    throwOnError: false,
    staleTime: 60_000,
  });
}

/**
 * The OpenCTI Organization a tracked organization is linked to, read by id so
 * the Edit drawer names it instead of showing its raw id (UX round 1 B5 of
 * #9443). A failed read stays on the field, never on the page.
 */
export function useOpenCtiIdentity(identityId: string | null, enabled: boolean) {
  return useQuery<OpenCtiIdentity>({
    queryKey: [...KEY, "opencti-identity", identityId],
    queryFn: () => api.get(`/organizations/opencti-identities/${encodeURIComponent(identityId ?? "")}`),
    enabled: enabled && !!identityId,
    retry: false,
    throwOnError: false,
    staleTime: 300_000,
  });
}

export function useOrganizations() {
  return useQuery<Organization[]>({
    queryKey: KEY,
    queryFn: () => api.get("/organizations"),
  });
}

export function useCreateOrganization() {
  const qc = useQueryClient();
  return useMutation<Organization, Error, OrganizationInput>({
    mutationFn: (body) => api.post("/organizations", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

export function useUpdateOrganization() {
  const qc = useQueryClient();
  return useMutation<Organization, Error, { id: string; monitoring?: "on" | "off" } & OrganizationInput>({
    mutationFn: ({ id, ...body }) => api.patch(`/organizations/${id}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

/** What keeps an organization from being watched (`services/organization/monitoring.py` REQUIREMENTS). */
type MonitoringRequirement = "not_recorded" | "opencti_not_connected" | "source_off" | "path_off" | "not_linked";

/** The real state of the monitoring (#7464): `connected` only once OpenCTI's trigger was read and watches it. */
export interface MonitoringStatus {
  organization_id: string;
  monitoring: string;
  state: "off" | "connected" | "unavailable" | "error";
  reason_code: CtemPlatformSourceReasonCode | null;
  reason_params: Record<string, string>;
  fix_route: string | null;
  checked_at: string | null;
  blocked_by: MonitoringRequirement | null;
  blocked_fix_route: string | null;
}

export interface MonitoringDetail extends MonitoringStatus {
  primary_assets: string[];
  unknown_primary_assets: string[];
  revision: number | null;
  held_events: number;
}

/** One organization of a bulk change; `refused` says why it was left as it was. */
export interface MonitoringResult extends MonitoringStatus {
  name: string;
  refused: MonitoringRequirement | "not_tracked" | null;
}

export interface MonitoringPreview {
  window_days: number;
  reports: number;
  incidents: number;
  capped: boolean;
}

const MONITORING_KEY = [...KEY, "monitoring"] as const;

/** The last checked state of every tracked organization. A failed read leaves the switch's own word in the list. */
export function useMonitoringStatuses() {
  return useQuery<MonitoringStatus[]>({
    queryKey: MONITORING_KEY,
    queryFn: () => api.get("/organizations/monitoring"),
    retry: false,
    throwOnError: false,
  });
}

/** One organization's state, its trigger read in OpenCTI now, and the primary assets linked to it. */
export function useOrganizationMonitoring(id: string | null) {
  const qc = useQueryClient();
  return useQuery<MonitoringDetail>({
    queryKey: [...MONITORING_KEY, id],
    queryFn: async () => {
      const detail = await api.get<MonitoringDetail>(`/organizations/${id}/monitoring`);
      const listed = qc.getQueryData<MonitoringStatus[]>(MONITORING_KEY)?.find((status) => status.organization_id === id);
      // What this read found may change the state of every organization on the same trigger: the list is read again.
      if (listed && (listed.state !== detail.state || listed.reason_code !== detail.reason_code)) void qc.invalidateQueries({ queryKey: MONITORING_KEY, exact: true });
      return detail;
    },
    enabled: !!id,
    retry: false,
    throwOnError: false,
  });
}

/** How many reports and incidents named it in OpenCTI lately: what turning monitoring on would bring. */
export function useMonitoringPreview(id: string, enabled: boolean) {
  return useQuery<MonitoringPreview>({
    queryKey: [...MONITORING_KEY, id, "preview"],
    queryFn: () => api.get(`/organizations/${id}/monitoring/preview`),
    enabled,
    retry: false,
    throwOnError: false,
    staleTime: 300_000,
  });
}

/** Turn the monitoring of several organizations on or off, one result each. The caller says a refusal itself. */
export function useSwitchMonitoring() {
  const qc = useQueryClient();
  return useMutation<MonitoringResult[], Error, { organization_ids: string[]; monitoring: "on" | "off" }>({
    mutationFn: (body) => api.post("/organizations/monitoring", body),
    meta: { suppressGlobalErrorToast: true },
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

/** Set the primary assets that depend on an organization; `revision` is the one they were read at (409 when stale). */
export function useLinkPrimaryAssets() {
  const qc = useQueryClient();
  return useMutation<MonitoringDetail, Error, { id: string; primary_assets: string[]; revision: number | null }>({
    mutationFn: ({ id, ...body }) => api.put(`/organizations/${id}/primary-assets`, body),
    onSuccess: (saved, { id }) => qc.setQueryData([...MONITORING_KEY, id], saved),
  });
}

export function useArchiveOrganization() {
  const qc = useQueryClient();
  return useMutation<Organization, Error, string>({
    mutationFn: (id) => api.post(`/organizations/${id}/archive`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}
