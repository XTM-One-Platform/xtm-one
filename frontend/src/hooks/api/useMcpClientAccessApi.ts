// SPDX-License-Identifier: Apache-2.0

/** The MCP clients the signed-in person authorized (`/mcp-client-access`). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { AuthorizedMcpClient } from "@/types";

const QUERY_KEY = ["mcp-client-access"];

export function useMcpClientAccess() {
  return useQuery<AuthorizedMcpClient[]>({
    queryKey: QUERY_KEY,
    queryFn: () => api.get("/mcp-client-access"),
    // One card of the page: its table says the read failed and offers Retry,
    // where the app-wide policy would replace the whole page.
    throwOnError: false,
  });
}

/**
 * Ends one client's access; settled either way, the list is read again (another
 * tab may have ended it). The caller says what went wrong, in the reader's language.
 */
export function useEndMcpClientAccess() {
  const qc = useQueryClient();
  return useMutation<void, Error, string>({
    mutationFn: (clientId) => api.delete(`/mcp-client-access?client_id=${encodeURIComponent(clientId)}`),
    onSettled: () => qc.invalidateQueries({ queryKey: QUERY_KEY }),
    meta: { suppressGlobalErrorToast: true },
  });
}
