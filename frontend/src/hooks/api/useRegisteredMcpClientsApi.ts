// SPDX-License-Identifier: Apache-2.0

/** The MCP clients registered on the platform, for its administrators (`/admin/mcp-clients`). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { RegisteredMcpClient } from "@/types";

const QUERY_KEY = ["admin-mcp-clients"];

export function useRegisteredMcpClients(enabled: boolean) {
  return useQuery<RegisteredMcpClient[]>({
    queryKey: QUERY_KEY,
    queryFn: () => api.get("/admin/mcp-clients"),
    enabled,
    // The card's table says the read failed and offers Retry.
    throwOnError: false,
  });
}

/** Registers a client by hand; the dialog shows a refusal under its fields. */
export function useRegisterMcpClient() {
  const qc = useQueryClient();
  return useMutation<RegisteredMcpClient, Error, { name: string; redirect_uris: string[] }>({
    mutationFn: (body) => api.post("/admin/mcp-clients", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: QUERY_KEY }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Removes a client for everyone; settled either way, the list is read again. */
export function useRemoveMcpClient() {
  const qc = useQueryClient();
  return useMutation<void, Error, string>({
    mutationFn: (clientId) => api.delete(`/admin/mcp-clients?client_id=${encodeURIComponent(clientId)}`),
    onSettled: () => qc.invalidateQueries({ queryKey: QUERY_KEY }),
    meta: { suppressGlobalErrorToast: true },
  });
}
