// SPDX-License-Identifier: Apache-2.0

/** The accepted-risk ledger (#6744): every risk accepted on a CTEM case or entered directly. */
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { DataTableState } from "@/lib/data-table-state";
import { retryQuery } from "@/lib/query-outage-policy";
import type { CtemCaseSeverity } from "@/hooks/api/useCtemCasesApi";

interface Party {
  id: string | null;
  name: string;
}

export interface AcceptedRisk {
  id: string;
  title: string;
  cves: string[];
  /** Products, findings and the signals' own subjects accepted by name. */
  subjects: string[];
  products: string[];
  covers: { kind: "everywhere" | "place" | "devices" | "no_device"; count: number; names: string[] };
  priority: CtemCaseSeverity | null;
  known_exploited: boolean | null;
  cvss: number | null;
  epss: number | null;
  /** Null when it is not known who decided. */
  accepted_by: Party | null;
  accepted_at: string | null;
  accepted_via: string | null;
  decision_item_id: string | null;
  owner: Party | null;
  reason: string;
  reason_source: string | null;
  /** Null: a person said it has no end date. */
  expires_at: string | null;
  status: "active" | "ended" | "expired";
  ending_soon: boolean;
  ended_at: string | null;
  end_reason: string | null;
  origin: "case" | "direct";
  /** The case it was accepted on; null when entered directly, or when the case was merged or deleted. */
  case: { id: string; title: string; state: string } | null;
  /** Whether the sources still list what it covers open; "unknown" is never "no". */
  reported: "yes" | "no" | "unknown";
  reported_open: number | null;
  reported_total: number | null;
  signals_held: number;
  changed_by: "person" | "agent" | "platform";
  updated_at: string;
  can_change: boolean;
}

export interface AcceptedRiskItem {
  cves?: string[];
  subjects?: [string, string][];
  names?: string[];
  where: "everywhere" | "place" | "devices" | "no_device";
  reported_open: number | null;
  reported_total: number | null;
}

export interface AcceptedRiskEvent {
  at: string;
  actor_name: string;
  agent_name?: string;
  change: string;
  reason?: string;
  before?: Record<string, unknown>;
  after?: Record<string, unknown>;
}

export interface AcceptedRiskDetail extends AcceptedRisk {
  items: AcceptedRiskItem[];
  history: AcceptedRiskEvent[];
  /** What the history could not establish, for a person to confirm. */
  to_confirm: { code: string; names?: string[] }[];
  /** Sent back with a change, which is refused (409) when somebody changed the risk meanwhile. */
  revision: string;
  sources_read_at: string | null;
}

/** A signal an accepted risk holds: it opens no case. */
export interface HeldSignal {
  id: string;
  subject_kind: string;
  subject_ref: string;
  last_seen_at: string | null;
}

interface HeldSignalPage {
  items: HeldSignal[];
  total: number;
}

interface AcceptedRiskFacet {
  value: string;
  label: string;
  count: number;
}

export type AcceptedRiskScope = "active" | "ending_soon" | "ended" | "all";
export type AcceptedRiskGroup = "accepted_by" | "origin" | "product" | "month";

interface AcceptedRiskPage {
  items: AcceptedRisk[];
  total: number;
  /** The accepted risks of cases the reader does not see. */
  hidden: number;
  counts: Record<AcceptedRiskScope, number>;
  facets: Record<string, AcceptedRiskFacet[]>;
  group_counts?: Record<string, number>;
  can_add: boolean;
  sources_read_at: string | null;
}

export interface CoveredItem {
  what: string[];
  everywhere: boolean;
  places: string[];
}

/** A change to one accepted risk; a field left out is kept. */
export interface AcceptedRiskChange {
  reason?: string;
  owner_user_id?: string;
  owner_group_id?: string;
  expires_at?: string;
  no_end_date?: boolean;
  remove?: { what: string[]; places: string[] };
  add?: CoveredItem[];
  end?: boolean;
}

export interface AcceptedRiskImpact {
  held: number;
  judged_again: number;
  reaches: number;
  reaches_cases: number;
  /** Not every signal held was compared: `judged_again` is a minimum. */
  more: boolean;
  /** Not every current signal was compared: `reaches` and `reaches_cases` are minimums. */
  reaches_more: boolean;
  reopens_case_id: string | null;
  widens: boolean;
}

export interface BulkRiskChange {
  ids: string[];
  expires_at?: string;
  no_end_date?: boolean;
  end?: boolean;
}

interface BulkRefusal {
  id: string;
  title: string;
  reason: string;
}

export interface BulkRiskImpact {
  changes: number;
  refused: BulkRefusal[];
  held: number;
  judged_again: number;
  more: boolean;
  /** The cases that reopen as New at once: none on a change of date. */
  reopens: number;
  /** The cases still accepted: they reopen when the risks end. */
  cases: number;
  widens: boolean;
}

export interface NewAcceptedRisk extends Pick<AcceptedRiskChange, "owner_user_id" | "owner_group_id" | "expires_at" | "no_end_date"> {
  title: string;
  covers: CoveredItem[];
  reason: string;
}

const LEDGER_KEY = "ctem-accepted-risks";
/** The API's largest page: an export reads every match with it. */
const EXPORT_PAGE = 500;

export interface AcceptedRisksQuery {
  scope: AcceptedRiskScope;
  group: AcceptedRiskGroup | null;
  table: Pick<DataTableState, "filters" | "search" | "sort">;
}

/** The query string of a list read, without its page. Pure. */
export function acceptedRisksParams({ scope, group, table }: AcceptedRisksQuery): string {
  const params = new URLSearchParams({ scope });
  if (group) params.set("group", group);
  if (table.search.trim()) params.set("search", table.search.trim());
  if (table.sort) {
    params.set("sort", table.sort.key);
    params.set("order", table.sort.direction);
  }
  for (const [name, values] of Object.entries(table.filters)) for (const value of values) params.append(name, value);
  return params.toString();
}

export function useAcceptedRisks(query: AcceptedRisksQuery, page: { offset: number; limit: number }) {
  const params = acceptedRisksParams(query);
  return useQuery<AcceptedRiskPage>({
    queryKey: [LEDGER_KEY, "page", params, page.offset, page.limit],
    queryFn: () => api.get(`/ctem-accepted-risks?${params}&offset=${page.offset}&limit=${page.limit}`),
    placeholderData: keepPreviousData,
    retry: retryQuery,
    throwOnError: false,
  });
}

/** Every accepted risk the list matches, read on demand by its CSV export. */
export async function readEveryAcceptedRisk(query: AcceptedRisksQuery): Promise<AcceptedRisk[]> {
  const params = acceptedRisksParams({ ...query, group: null });
  const rows: AcceptedRisk[] = [];
  for (;;) {
    const page = await api.get<AcceptedRiskPage>(`/ctem-accepted-risks?${params}&offset=${rows.length}&limit=${EXPORT_PAGE}`);
    rows.push(...page.items);
    if (page.items.length === 0 || rows.length >= page.total) return rows;
  }
}

/** The accepted risks in force, the first to end first. */
export function useActiveAcceptedRisks() {
  return useQuery<AcceptedRiskPage>({
    queryKey: [LEDGER_KEY, "active"],
    queryFn: () => api.get(`/ctem-accepted-risks?status=active&sort=expires_at&order=asc&limit=${EXPORT_PAGE}`),
    retry: retryQuery,
    throwOnError: false,
  });
}

/** The accepted risk in force of a case, null when the ledger holds none. */
export async function readAcceptedRiskOfCase(caseId: string): Promise<AcceptedRisk | null> {
  const page = await api.get<AcceptedRiskPage>(`/ctem-accepted-risks?status=active&case_id=${encodeURIComponent(caseId)}&limit=1`);
  return page.items[0] ?? null;
}

export function useAcceptedRiskOfCase(caseId: string, enabled: boolean) {
  return useQuery<AcceptedRisk | null>({
    queryKey: [LEDGER_KEY, "case", caseId],
    queryFn: () => readAcceptedRiskOfCase(caseId),
    enabled,
    retry: retryQuery,
    throwOnError: false,
  });
}

export function useAcceptedRisk(id: string | undefined) {
  return useQuery<AcceptedRiskDetail>({
    queryKey: [LEDGER_KEY, "one", id],
    queryFn: () => api.get(`/ctem-accepted-risks/${encodeURIComponent(id ?? "")}`),
    enabled: Boolean(id),
    retry: retryQuery,
    throwOnError: false,
  });
}

function heldSignalsPath(id: string, { search, sort }: Pick<DataTableState, "search" | "sort">, offset: number, limit: number): string {
  const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
  if (search.trim()) params.set("search", search.trim());
  if (sort) {
    params.set("sort", sort.key);
    params.set("order", sort.direction);
  }
  return `/ctem-accepted-risks/${encodeURIComponent(id)}/signals?${params}`;
}

/** One page of the signals an accepted risk holds, searched and sorted by the server. */
export function useHeldSignals(id: string, table: DataTableState) {
  const path = heldSignalsPath(id, table, table.page * table.pageSize, table.pageSize);
  return useQuery<HeldSignalPage>({
    queryKey: [LEDGER_KEY, "signals", path],
    queryFn: () => api.get(path),
    placeholderData: keepPreviousData,
    retry: retryQuery,
    throwOnError: false,
  });
}

/** Every signal the table matches, read on demand by its CSV export. */
export async function readEveryHeldSignal(id: string, table: DataTableState): Promise<HeldSignal[]> {
  const rows: HeldSignal[] = [];
  for (;;) {
    const page = await api.get<HeldSignalPage>(heldSignalsPath(id, table, rows.length, EXPORT_PAGE));
    rows.push(...page.items);
    if (page.items.length === 0 || rows.length >= page.total) return rows;
  }
}

/** What a change to come does, read without writing it; null while there is nothing to ask. */
export function useAcceptedRiskImpact<T extends AcceptedRiskImpact | BulkRiskImpact>(path: string, body: unknown | null) {
  return useQuery<T>({
    queryKey: [LEDGER_KEY, "impact", path, body],
    queryFn: () => api.post(`/ctem-accepted-risks${path}`, body),
    enabled: body !== null,
    // The signals move: a dialog opened again reads it again.
    gcTime: 0,
    retry: false,
    throwOnError: false,
  });
}

/** An accepted risk changes its case too: the lists of both are read again. */
function useLedgerWrite<Answer, Body>(write: (body: Body) => Promise<Answer>) {
  const qc = useQueryClient();
  return useMutation<Answer, Error, Body>({
    mutationFn: write,
    // The dialog says why it was refused.
    meta: { suppressGlobalErrorToast: true },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: [LEDGER_KEY], predicate: (q) => q.queryKey[1] !== "impact" });
      void qc.invalidateQueries({ queryKey: ["ctem-cases"] });
    },
  });
}

export function useChangeAcceptedRisk(id: string) {
  return useLedgerWrite<AcceptedRiskDetail & { impact: AcceptedRiskImpact }, AcceptedRiskChange & { why: string; revision: string }>((body) =>
    api.patch(`/ctem-accepted-risks/${encodeURIComponent(id)}`, body),
  );
}

export function useChangeAcceptedRisks() {
  return useLedgerWrite<{ changed: string[]; refused: BulkRefusal[] }, BulkRiskChange & { why: string }>((body) =>
    api.post("/ctem-accepted-risks/bulk", body),
  );
}

export function useAddAcceptedRisk() {
  return useLedgerWrite<AcceptedRiskDetail, NewAcceptedRisk>((body) => api.post("/ctem-accepted-risks", body));
}
