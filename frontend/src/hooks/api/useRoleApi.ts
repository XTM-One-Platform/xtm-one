// SPDX-License-Identifier: Apache-2.0

/** Roles (#4093): what the members of a group may create. Administrators only (`/roles`). */

import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { Role, RolesList } from "@/types";

const ROLES_KEY = ["roles"] as const;

/** A role change reaches what every member of its groups may do: their `me` too. */
function refreshRoles(qc: QueryClient) {
  qc.invalidateQueries({ queryKey: ROLES_KEY });
  qc.invalidateQueries({ queryKey: ["me"] });
}

export function useRoles(options: { enabled?: boolean } = {}) {
  return useQuery<RolesList>({
    queryKey: ROLES_KEY,
    queryFn: () => api.get("/roles"),
    enabled: options.enabled ?? true,
  });
}

export interface RoleWrite {
  name: string;
  description?: string | null;
  capabilities: string[];
}

/** The dialog says what went wrong in its own line: no second, generic toast. */
const OWN_ERROR = { suppressGlobalErrorToast: true } as const;

export function useCreateRole() {
  const qc = useQueryClient();
  return useMutation<Role, Error, RoleWrite>({
    mutationFn: (body) => api.post("/roles", body),
    meta: OWN_ERROR,
    onSuccess: () => refreshRoles(qc),
  });
}

export function useUpdateRole() {
  const qc = useQueryClient();
  return useMutation<Role, Error, { id: string } & RoleWrite>({
    mutationFn: ({ id, ...body }) => api.put(`/roles/${id}`, body),
    meta: OWN_ERROR,
    onSuccess: () => refreshRoles(qc),
  });
}

export function useDeleteRole() {
  const qc = useQueryClient();
  return useMutation<void, Error, string>({
    mutationFn: (id) => api.delete(`/roles/${id}`),
    meta: OWN_ERROR,
    onSuccess: () => refreshRoles(qc),
  });
}

export function useSetDefaultRole() {
  const qc = useQueryClient();
  return useMutation<Role, Error, string>({
    mutationFn: (roleId) => api.put("/roles/default", { role_id: roleId }),
    meta: OWN_ERROR,
    onSuccess: () => refreshRoles(qc),
  });
}

export function useSetRoleGroups() {
  const qc = useQueryClient();
  return useMutation<Role, Error, { id: string; groupIds: string[] }>({
    mutationFn: ({ id, groupIds }) => api.put(`/roles/${id}/groups`, { group_ids: groupIds }),
    meta: OWN_ERROR,
    onSuccess: () => refreshRoles(qc),
  });
}
