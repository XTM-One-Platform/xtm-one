// SPDX-License-Identifier: Apache-2.0

/**
 * Organizations (#9157, slice M2): the primary organization and the tracked
 * ones (providers, customers, partners, subsidiaries). The list is read by
 * every signed-in user; add, edit and archive are for administrators. A
 * tracked organization starts with monitoring off (dev-docs/ctem-fleets.md
 * section 9.7): nothing here switches it on.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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
  return useMutation<Organization, Error, { id: string } & OrganizationInput>({
    mutationFn: ({ id, ...body }) => api.patch(`/organizations/${id}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

export function useArchiveOrganization() {
  const qc = useQueryClient();
  return useMutation<Organization, Error, string>({
    mutationFn: (id) => api.post(`/organizations/${id}/archive`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}
