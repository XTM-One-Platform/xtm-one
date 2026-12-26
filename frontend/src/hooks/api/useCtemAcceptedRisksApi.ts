// SPDX-License-Identifier: Apache-2.0

/** The accepted-risk ledger (#6744): every risk accepted on a CTEM case or entered directly. */
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { retryQuery } from "@/lib/query-outage-policy";

export interface AcceptedRisk {
  id: string;
  title: string;
  cves: string[];
  covers: { kind: "everywhere" | "place" | "devices" | "no_device"; count: number; names: string[] };
  owner: { id: string | null; name: string } | null;
  reason: string;
  /** Null: a person said it has no end date. */
  expires_at: string | null;
  status: "active" | "ended" | "expired";
  origin: "case" | "direct";
  /** The case it was accepted on; null when entered directly, or when the case was merged or deleted. */
  case: { id: string; title: string; state: string } | null;
}

interface AcceptedRiskPage {
  items: AcceptedRisk[];
  total: number;
  /** The accepted risks of cases the reader does not see. */
  hidden: number;
}

/** The accepted risks in force, the first to end first; the API pages at 500. */
export function useActiveAcceptedRisks() {
  return useQuery<AcceptedRiskPage>({
    queryKey: ["ctem-accepted-risks", "active"],
    queryFn: () => api.get("/ctem-accepted-risks?status=active&sort=expires_at&order=asc&limit=500"),
    retry: retryQuery,
    throwOnError: false,
  });
}
