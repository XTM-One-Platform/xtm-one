// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM signals (dev-docs/ctem-signals.md): the changes in exposure that start
 * the loop. Read as the caller may see them; the activity stream frame
 * `ctem_signal_update` (dev-docs/ctem-loop-visibility.md section 5) invalidates
 * the `["ctem-signals"]` keys, so a recorded signal shows without a reload.
 */
import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, notFoundIsOrdinary } from "@/lib/api";
import { ctemCasesPollInterval, ctemCasesRetry } from "./useCtemCasesApi";

const CTEM_SIGNAL_STATES = ["new", "confirmed", "to_validate", "discarded", "watchlist", "case_opened"] as const;
export type CtemSignalState = (typeof CTEM_SIGNAL_STATES)[number];
type CtemLens = "inside" | "outside" | "world";

/**
 * A decision record as the reconcile and scope gate writes it (version 1,
 * dev-docs/ctem-scope-gate.md section 6): `reason_code` and `reason_params`
 * are what the UI translates; `reason` is the English line agents read.
 */
export interface CtemDecisionRecord {
  version?: number;
  outcome?: string;
  state?: string;
  reason?: string;
  reason_code?: string;
  /** #7389: the criticality rule names a missing level null and whether primary assets are configured. */
  reason_params?: Record<string, string | number | boolean | null>;
  inputs?: { lens?: string; source_provider?: string; cves?: string[] } & Record<string, unknown>;
  reconcile?: {
    assets?: string[];
    /** UX r2 B7 on #1995: the profile asset list was cut at its cap, so `assets` is a floor, not the total. */
    assets_capped?: boolean;
    primary_assets_named?: string[];
    products?: string[];
    /** #1720 / #2523: every software reference the gate tried against the inventory and shipped products. */
    software_refs?: string[];
    /**
     * #2171 / #2523: how the OpenCTI software read went ("read", "no reader", "no OpenCTI access",
     * "OpenCTI did not answer"; #2542: "not needed", "not applicable", "not read"; null on older records).
     */
    cve_lookup?: string | null;
    threat_lookup?: string | null;
    lenses?: string[];
    confidence?: string;
  } & Record<string, unknown>;
  scope?: {
    criticality?: string | null;
    threshold?: string;
    /** #7389: whether the criticality rule let the signal in; older records carry none. */
    criticality_met?: boolean;
    /**
     * What gave the criticality: an asset, a primary asset, an owned domain (CTEM-29), a risk scenario.
     * A primary asset source carries its first chains (`chain`), how many there are (`chain_total`)
     * and how many inventory assets reach it (`assets_total`, #1979); older records carry none.
     */
    sources?: { from: string; name: string; criticality?: string; chain?: unknown; chain_total?: number; assets_total?: number }[];
    risk_scenarios?: { id: string; name: string }[];
  } | null;
  /** `evaluated` false (#7563): no configured source can give the score, so the check did not run. */
  policy_checks?: { rule: string; value?: unknown; threshold?: unknown; passed: boolean; evaluated?: boolean }[];
  severity?: string | null;
  decided_at?: string;
  /** #2542: an OpenCTI software read the subject needed did not answer; the gate retries it. */
  incomplete?: boolean;
  /** #2542: how many decisions were taken while that read kept failing. */
  lookup_attempts?: number;
  /** #6237: "opencti" while the signal stays new waiting for an OpenCTI read (retried until a read answers). */
  waiting_for?: "opencti";
  /** #6237: when the first attempt found the read missing. */
  waiting_since?: string;
}

/** #6237: the signals waiting for an OpenCTI read, said once at the page level; null when none waits. */
interface CtemOpenctiWait {
  /** The signals OpenCTI did not answer for. */
  count: number;
  since: string | null;
  /** #7323: the signals no account could read OpenCTI for: not an outage. */
  no_account?: number;
  no_account_since?: string | null;
  last_attempt: string | null;
}

/** Where a signal's case stands in the loop stages after "Case opened" (`case_progress` in backend/app/services/ctem/signals/signals.py, #4447). */
interface CtemSignalCaseProgress {
  stage: "prioritize" | "validate" | "decide" | "mobilize" | "retest" | "close";
  status: "current" | "passed" | "stopped";
  case_state: string;
  /** A closed case's resolution kind (`accepted_risk` for an accepted risk), else null. */
  resolution_kind: string | null;
  /** When the case first entered each stage it went through, by stage key. */
  reached: Partial<Record<"prioritize" | "validate" | "decide" | "mobilize" | "retest" | "close", string | null>>;
  /** #6305: when this signal was attached to the case (its earliest `signal` event), null when unknown. */
  joined_at?: string | null;
  /** #6305: when the case itself was opened. */
  case_opened_at?: string | null;
}

/** One signal as the API answers it (`to_dict` in backend/app/services/ctem/signals/signals.py). */
export interface CtemSignal {
  id: string;
  trigger_path: string;
  trigger_path_label: string;
  lens: CtemLens;
  /** external_id is the dedupe key (path 11: "<OpenCTI id>:<organization id>"); entity_id, sent only when it differs, is the object's id in its module, the one a pivot opens. */
  /** providers: the providers that saw it, in order (#4013: `shodan+censys` reads ["shodan", "censys"]). */
  source: { provider: string; providers?: string[]; external_id: string; entity_id?: string | null };
  subject: { kind: string; ref: string; label: string };
  observed_at: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  seen_count: number;
  /** #4439: a list row carries `software`, the product family an inside signal names, beside `link`. */
  evidence: { link?: string; software?: string[] } & Record<string, unknown>;
  state: CtemSignalState;
  decision: CtemDecisionRecord | null;
  case_id: string | null;
  /** #4241: on a list row, "open" or "closed" by the state of the signal's case, null for a signal in no case. */
  case_state?: "open" | "closed" | null;
  /** #4447: on one signal read by id, where its case stands in the loop stages after "Case opened"; null without a case it may read. */
  case_progress?: CtemSignalCaseProgress | null;
  recorded_via: string;
  /** #2726: on one unmatched signal read by id, the days after which an unseen one is deleted (0: kept). */
  unmatched_retention_days?: number;
}

/**
 * The count key of a signal stored `case_opened` whose case is closed (#4241): the server counts it
 * apart, so `case_opened` is the live work of open cases only. The list filters on it too (`state=case_closed`).
 */
const CTEM_CASE_CLOSED_COUNT = "case_closed";

/**
 * What the Signals list filters and counts on (#4241, UX r1 B1 on #4262): the stored states, and
 * `case_closed` for the signals of a closed case, so every count on screen opens its own rows.
 */
export type CtemSignalFilterState = CtemSignalState | typeof CTEM_CASE_CLOSED_COUNT;
export const CTEM_SIGNAL_FILTER_STATES: readonly CtemSignalFilterState[] = [...CTEM_SIGNAL_STATES, CTEM_CASE_CLOSED_COUNT];

/** The counts by state a signal read answers, with the closed-case signals apart (#4241). */
export type CtemSignalStateCounts = Partial<Record<CtemSignalFilterState, number>>;

/**
 * The stage views of the home exposure funnel (#4492): one list filter that keeps several counted
 * states, so the In scope and Validated figures open exactly the rows they count. The backend twin is
 * `SIGNAL_STAGE_VIEWS` in backend/app/services/ctem/signals/signals.py; the funnel reads its stages from here.
 */
export const CTEM_SIGNAL_STAGE_VIEWS = {
  in_scope: ["to_validate", "watchlist", "confirmed", "case_opened", CTEM_CASE_CLOSED_COUNT],
  validated: ["confirmed", "case_opened", CTEM_CASE_CLOSED_COUNT],
} as const satisfies Record<string, readonly CtemSignalFilterState[]>;
export type CtemSignalStageView = keyof typeof CTEM_SIGNAL_STAGE_VIEWS;
/** What the list's `state` filter takes: a counted state or a stage view (#4492). */
export type CtemSignalListFilter = CtemSignalFilterState | CtemSignalStageView;

/** True for a stage view of the exposure funnel (#4492). */
export function isSignalStageView(state: string | null | undefined): state is CtemSignalStageView {
  return state != null && Object.prototype.hasOwnProperty.call(CTEM_SIGNAL_STAGE_VIEWS, state);
}

/** The counted states a list filter keeps: the stage view's members, or the one state. */
export function signalFilterMembers(state: CtemSignalListFilter): readonly CtemSignalFilterState[] {
  return isSignalStageView(state) ? CTEM_SIGNAL_STAGE_VIEWS[state] : [state];
}

/** The state a signal reads as: `case_closed` for a `case_opened` signal whose case is closed (#4241). */
export function signalShownState(signal: Pick<CtemSignal, "state" | "case_state">): CtemSignalFilterState {
  return signal.state === "case_opened" && signal.case_state === "closed" ? CTEM_CASE_CLOSED_COUNT : signal.state;
}

/** Every signal the counts hold, the signals of closed cases included (#4241). */
export function signalCountsTotal(counts: CtemSignalStateCounts): number {
  return CTEM_SIGNAL_STATES.reduce((sum, s) => sum + (counts[s] ?? 0), counts[CTEM_CASE_CLOSED_COUNT] ?? 0);
}

export interface CtemSignalList {
  total: number;
  counts: CtemSignalStateCounts;
  signals: CtemSignal[];
}

/** The newest signals the caller sees, for the Live activity card. */
export function useRecentCtemSignals(limit = 6) {
  return useQuery<CtemSignalList>({
    queryKey: ["ctem-signals", "recent", limit],
    queryFn: () => api.get(`/ctem-signals?limit=${limit}`),
    retry: ctemCasesRetry,
    // The stream frame is the accelerator; the slow poll stays the floor and
    // stops after a refused read (#11999), as the cases sections do.
    refetchInterval: (query) => ctemCasesPollInterval(query.state.status, query.state.error),
    throwOnError: false,
  });
}

/** The slowest floor of a full signal read (the Signals page): a refetch re-reads every page (#2767). */
export const SIGNAL_FULL_READ_POLL_MS = 5 * 60_000;

/** The offset of the next page of a signal list, or undefined once every signal of its total is loaded. */
export function nextSignalPageOffset(last: CtemSignalList, pages: CtemSignalList[]): number | undefined {
  const loaded = pages.reduce((sum, page) => sum + page.signals.length, 0);
  return last.signals.length > 0 && loaded < last.total ? loaded : undefined;
}

/**
 * Whether a full read loads its next page now. Only while the query is idle: a next page asked
 * during a background refetch cancels that refetch (fetchNextPage's default), whose restart asks
 * again, a loop that re-read every loaded page about once a second until the tab ran out of
 * memory (#2767).
 */
export function shouldLoadNextSignalPage(query: { hasNextPage: boolean; isFetching: boolean; isError: boolean }): boolean {
  return query.hasNextPage && !query.isFetching && !query.isError;
}

/**
 * The signals in one state (or every state), a page of 50 at a time through
 * `offset`, for the signal list of the loop trace (CTEM-01-UI; #877 UX round 1
 * B2: every signal reachable). Same stream key family as the recent read, so a
 * recorded signal joins the open list without a reload. `triggerPath` narrows
 * it to one trigger path (#1189). The Signals page (#1263) reads every page of
 * one path at 200 a time, so its table searches, sorts and exports them all.
 *
 * A refetch of an infinite query re-reads every loaded page, so a full read
 * (`fullRead`, the Signals page) never polls at the cases' 30 s floor: it
 * re-read every signal of the state twice a minute and drove the tab out of
 * memory with 3,000 signals (#2767). Its floor is SIGNAL_FULL_READ_POLL_MS;
 * the coalesced `ctem_signal_update` frames (useActivityStream) are the
 * accelerator.
 */
export function useCtemSignalList(
  state: CtemSignalState | null,
  limit = 50,
  enabled = true,
  triggerPath: string | null = null,
  fullRead = false,
) {
  const query = `${state ? `&state=${state}` : ""}${triggerPath ? `&trigger_path=${encodeURIComponent(triggerPath)}` : ""}`;
  return useInfiniteQuery({
    queryKey: ["ctem-signals", "list", state ?? "all", limit, triggerPath ?? "all"],
    queryFn: ({ pageParam }): Promise<CtemSignalList> => api.get(`/ctem-signals?limit=${limit}&offset=${pageParam}${query}`),
    initialPageParam: 0,
    getNextPageParam: nextSignalPageOffset,
    enabled,
    retry: ctemCasesRetry,
    refetchInterval: (q) => {
      const floor = ctemCasesPollInterval(q.state.status, q.state.error);
      return fullRead && floor !== false ? Math.max(floor, SIGNAL_FULL_READ_POLL_MS) : floor;
    },
    throwOnError: false,
  });
}

/** The counts the Signals table's Filters panel and state tabs draw (#3158), by the server on every match. */
interface CtemSignalFacets {
  trigger_path: Record<string, number>;
  source: Record<string, number>;
  state: CtemSignalStateCounts;
}

export interface CtemSignalPage extends CtemSignalList {
  facets?: CtemSignalFacets;
  /** #6237: OpenCTI not answering: how many signals wait for it and since when. */
  opencti_wait?: CtemOpenctiWait | null;
}

/** What the Signals page asks the server for one page (#3158): its state, filters, search, sort and page. */
export interface CtemSignalPageQuery {
  state: CtemSignalListFilter | null;
  /** Keep the signals created at or after it (ISO), the 72 h number tile's window (#4492). */
  recordedSince?: string | null;
  triggerPaths: string[];
  sources: string[];
  q: string;
  sort: { key: string; direction: "asc" | "desc" } | null;
  offset: number;
  limit: number;
}

/** The table's column keys and the API's sorts (`SIGNAL_SORTS` in backend/app/services/ctem/signals/signals.py). */
const SIGNAL_SORT_OF_COLUMN: Record<string, string> = {
  subject: "subject",
  path: "path",
  lens: "lens",
  source: "source",
  state: "state",
  first_seen: "first_seen",
  last_seen: "last_seen",
  case: "case",
};

/** The query string of one Signals page read (#3158), `view=row` (no decision record) and the facets asked. */
function signalPageParams(query: Omit<CtemSignalPageQuery, "offset" | "limit">, offset: number, limit: number, facets: boolean): string {
  const params = new URLSearchParams({ view: "row", limit: String(limit), offset: String(offset) });
  if (facets) params.set("facets", "true");
  if (query.state) params.set("state", query.state);
  if (query.recordedSince) params.set("recorded_since", query.recordedSince);
  for (const path of query.triggerPaths) params.append("trigger_path", path);
  for (const source of query.sources) params.append("source_provider", source);
  if (query.q.trim()) params.set("q", query.q.trim());
  const sort = query.sort ? SIGNAL_SORT_OF_COLUMN[query.sort.key] : undefined;
  if (sort && query.sort) {
    params.set("sort", sort);
    params.set("direction", query.sort.direction);
  }
  return params.toString();
}

/** How long a page of the Signals table stays fresh (#3158): a state tab visited again draws at once. */
const SIGNAL_PAGE_STALE_MS = 30_000;

/**
 * One page of the Signals table read by the server (#3158), with its facet counts. Replaces the
 * full read of every signal (#2767), which downloaded each signal's decision record (up to 75 KB)
 * and re-read every page on each stream frame. The previous page stays drawn while the next one
 * loads, a visited page is fresh for SIGNAL_PAGE_STALE_MS, and the coalesced `ctem_signal_update`
 * frame refreshes the page on screen only (it is the one active query under ["ctem-signals", "page"]).
 */
export function useCtemSignalPage(query: CtemSignalPageQuery) {
  const { offset, limit, ...rest } = query;
  return useQuery<CtemSignalPage>({
    queryKey: ["ctem-signals", "page", rest.state ?? "all", rest.recordedSince ?? "any", rest.triggerPaths, rest.sources, rest.q.trim(), rest.sort, offset, limit],
    queryFn: () => api.get(`/ctem-signals?${signalPageParams(rest, offset, limit, true)}`),
    placeholderData: keepPreviousData,
    staleTime: SIGNAL_PAGE_STALE_MS,
    retry: ctemCasesRetry,
    refetchInterval: (q) => {
      const floor = ctemCasesPollInterval(q.state.status, q.state.error);
      return floor === false ? false : Math.max(floor, SIGNAL_FULL_READ_POLL_MS);
    },
    throwOnError: false,
  });
}

/** Every signal the Signals table's filters keep, read 200 at a time for its CSV export (#3158). */
export async function readEverySignal(query: Omit<CtemSignalPageQuery, "offset" | "limit">): Promise<CtemSignal[]> {
  const out: CtemSignal[] = [];
  for (let offset = 0; ; offset += 200) {
    const page: CtemSignalList = await api.get(`/ctem-signals?${signalPageParams(query, offset, 200, false)}`);
    out.push(...page.signals);
    if (page.signals.length === 0 || out.length >= page.total) return out;
  }
}

/**
 * The signals that opened or joined one case, for its "Opened by" card
 * (CTEM-03-UI, #892). Read as the caller may see them; the `ctem_case_update`
 * frame of the case refreshes it.
 */
export function useCtemCaseSignals(caseId: string | undefined) {
  return useQuery<CtemSignalList>({
    queryKey: ["ctem-signals", "case", caseId],
    queryFn: () => api.get(`/ctem-signals?case_id=${caseId}&limit=50`),
    enabled: Boolean(caseId),
    retry: ctemCasesRetry,
    throwOnError: false,
  });
}

/**
 * Connected (a bound source), error (a source XTM One provisions is in error, #2434), not set up (a source
 * XTM One provisions, its provider connected, switched on nowhere), off (a pass whose provider is connected
 * but which does not run, #1344), not connected (no integration of a source's provider is connected) or
 * agents and API only (no source).
 */
export type CtemSignalPathStatus = "enabled" | "partly_enabled" | "error" | "not_set_up" | "off" | "not_connected" | "agents_api";

/** One way a trigger path is fired (#1189): an integration listener, a scheduled pass or the OpenCTI PIR playbook. */
export interface CtemSignalPathSource {
  provider: string;
  kind: "listener" | "pass" | "pir_playbook" | "webhook" | "cases_reader" | "sync";
  /** The English line naming the event that fires the path (an i18n key). */
  event: string;
  /** Bound for the caller: a connected integration they can see (and, for a pass, the pass runs on it). */
  bound: boolean;
  /** A pass whose provider is connected but which does not run: turned off, or no integration it can pick (#1344). */
  off?: boolean;
  /** A source XTM One provisions, its provider connected, switched on on none of its integrations (#2434). */
  not_set_up?: boolean;
  /** The integrations on which this source XTM One provisions is in error (#2434). */
  error_count?: number;
  /** Per integration in error: its reason, last attempt and fix (#2637). */
  errors?: CtemSourceErrorDetail[];
  /** Switched off after a refused enable for a missing setting: Not configured, never Error (#2637). */
  not_configured?: boolean;
  /** On, with nothing to watch until a tracked organization is monitored (#7504). */
  no_organization_monitored?: boolean;
  /** Taken off this path by an administrator (#1445): never bound here, it still feeds its other paths. */
  excluded?: boolean;
  /** Bound before the exclusion: the source is connected and would feed the path if not excluded (#1445). */
  available?: boolean;
  /** The other trigger paths this source feeds (a pass is organization-wide: one switch feeds them all). */
  also_feeds?: string[];
  /** The key the profile names it by: `provider:kind`, `provider:kind:name` when named (#2436). */
  key?: string;
  /** Tells apart two sources of one provider and kind on one path (#2436). */
  name?: string;
  /** False: the source records nothing until an administrator switches it on for the path (#2436). */
  default_on?: boolean;
  /** Signals this source recorded on the path in the last 30 days, and the last one (#2436). */
  count_30d?: number;
  last_signal_at?: string | null;
  /** A generic signed webhook source (#2506): its id, and why its last delivery recorded nothing. */
  webhook_id?: string;
  last_error?: string | null;
  /** Each integration this source reads, by name, with its own state and "Use on this source" (#2736). */
  integrations?: CtemSourceIntegration[];
  /** The webhook events this source reads, and every one the sources of its provider read together (#6860). */
  webhook_events?: string[];
  provider_webhook_events?: string[];
}

/** The repositories whose open alerts were not read for one reason: how many, the first ones, the permission to grant (#6860). */
interface CtemSourceReadGap {
  reason: string;
  count: number;
  names: string[];
  permission?: string;
}

/**
 * One integration a source reads (#2736): its state, whether a webhook delivery from it is trusted (a webhook secret
 * is set), its last verified delivery and whether it is used on the source (`signal_sources.excluded_integrations`).
 * The provider's OAuth default app reads as id `oauth_default`.
 */
export interface CtemSourceIntegration {
  id: string;
  name: string;
  status: string;
  webhook_secret_set: boolean;
  last_delivery_at: string | null;
  used: boolean;
  /** The webhooks XTM One made for it that leave out an event of this source, with what is missing (#6860). */
  incomplete_webhooks?: { hook_id: number; target: string; missing: string[] }[];
  /** How many webhooks XTM One made for it; none while it delivers: its webhook was made by hand (#6860). */
  managed_webhooks?: number;
  /** Where the last findings read could not list the open alerts of this source, per reason; empty when it read all (#6860). */
  read_gaps?: CtemSourceReadGap[];
}

/** One trigger path with the signals the caller sees on it (`GET /ctem-signals/paths`, CTEM-30). */
export interface CtemSignalPath {
  id: string;
  label: string;
  default_lens: CtemLens;
  /** An integration listener records signals on this path. */
  listener: boolean;
  counts: CtemSignalStateCounts;
  total: number;
  /** A listener feeds it or it holds a signal; otherwise it reads "Not configured", never 0. */
  configured: boolean;
  /** What fires it, in one sentence (an i18n key, #1189). */
  description?: string;
  sources?: CtemSignalPathSource[];
  status?: CtemSignalPathStatus;
  /** Signals the caller sees, last seen in the last 30 days. */
  count_30d?: number;
  last_signal_at?: string | null;
  /** No signal in 30 days: why its pass raised nothing, when the attack-surface pass says it (#2634). */
  quiet_reason?: CtemSignalQuietReason;
  /** Its sources on, and its sources that are or could be on here (#2506). */
  sources_enabled?: number;
  sources_available?: number;
  /** Why a path that is on recorded no signal in 30 days (#2642); absent when it did or is not on. */
  silent_reason?: CtemSignalPathSilentReason | null;
}

/** The codes `silent_reason` answers on `GET /ctem-signals/paths` (#2642). */
export type CtemSilentReasonCode = "never_evaluated" | "no_asset_past_threshold" | "upstream_sync_failed" | "upstream_sync_off" | "upstream_sync_late" | "upstream_sync_once" | "listener_never_fired" | "no_organization_monitored" | "inventory_truncated";

/** Why a path that is on records nothing, with the last inventory evaluation of path 6 when there is one (#2642). */
export interface CtemSignalPathSilentReason {
  code: CtemSilentReasonCode;
  detail: string;
  evaluation?: {
    at?: string;
    evaluated?: number;
    stale_after_days?: number;
    failed_syncs?: number;
    withheld_sync_failed?: number;
    withheld_sync_off?: number;
    withheld_sync_late?: number;
    withheld_sync_once?: number;
  };
}

/** Why an outside path raised nothing (#2634): a code the screen words (quiet-reason.ts) and its data. */
export interface CtemSignalQuietReason {
  code: string;
  /** The last pass, ISO 8601. */
  at?: string | null;
  count?: number;
  scopes?: string[];
  /** Scopes the provider answered nothing for, on a pass that still read hosts. */
  empty_scopes?: string[];
}

/** A generic signed webhook source of one trigger path (#2506, dev-docs/ctem-signals.md 4ter). */
export interface CtemWebhookSource {
  id: string;
  trigger_path: string;
  name: string;
  enabled: boolean;
  subject_kind: string;
  mapping: { id: string; label?: string; severity?: string };
  receiver_path: string;
  receiver_url: string;
  signature_header: string;
  secret_rotated_at: string | null;
  last_delivery_at: string | null;
  last_error: string | null;
  created_at: string | null;
  /** In the create and rotate answers only: shown once, never read back. */
  secret?: string;
}

export interface CtemWebhookSourceCreate {
  trigger_path: string;
  name: string;
  subject_kind?: string;
  mapping: { id: string; label?: string | null; severity?: string | null };
}

/** The webhook sources. Every CTEM right reads it; writes are administrators only (#5130). */
export function useCtemWebhookSources(enabled = true) {
  return useQuery<{ sources: CtemWebhookSource[] }>({
    queryKey: ["ctem-signals", "webhook-sources"],
    queryFn: () => api.get("/ctem-signals/webhook-sources"),
    enabled,
    retry: false,
    throwOnError: false,
  });
}

/** Create a webhook source, off; the answer carries its secret once. */
export function useCreateCtemWebhookSource() {
  const qc = useQueryClient();
  return useMutation<CtemWebhookSource, Error, CtemWebhookSourceCreate>({
    mutationFn: (body) => api.post("/ctem-signals/webhook-sources", body),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Switch a webhook source on or off, or change its name or mapping. */
export function useUpdateCtemWebhookSource() {
  const qc = useQueryClient();
  return useMutation<CtemWebhookSource, Error, { id: string } & Partial<Pick<CtemWebhookSourceCreate, "name" | "mapping">> & { enabled?: boolean }>({
    mutationFn: ({ id, ...body }) => api.patch(`/ctem-signals/webhook-sources/${encodeURIComponent(id)}`, body),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** A new secret for a webhook source; the old one is refused from now on. */
export function useRotateCtemWebhookSource() {
  const qc = useQueryClient();
  return useMutation<CtemWebhookSource, Error, string>({
    mutationFn: (id) => api.post(`/ctem-signals/webhook-sources/${encodeURIComponent(id)}/rotate`, {}),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** What a webhook source's mapping reads in a sample: nothing is recorded. */
export function useTestCtemWebhookSource() {
  return useMutation<
    { ok: boolean; reason?: string; id?: string; label?: string | null; severity?: string | null },
    Error,
    { id: string; sample: unknown }
  >({
    mutationFn: ({ id, sample }) => api.post(`/ctem-signals/webhook-sources/${encodeURIComponent(id)}/test`, { sample }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One source in error on one integration (#2637): its reason, last attempt and the fix. */
interface CtemSourceErrorDetail {
  integration_id: string;
  enabled: boolean;
  reason: string | null;
  reason_code: CtemPlatformSourceReasonCode | null;
  reason_params: Record<string, string>;
  last_attempt_at: string | null;
  fix: string;
  fix_route: string;
}

/**
 * A source XTM One provisions in its platform: off, connected, waiting (on, with no organization monitored yet,
 * #7504), in error with its reason (#2434), or not configured: switched off for a missing setting, never an error (#2637).
 */
export type CtemPlatformSourceStatus = "off" | "connected" | "waiting" | "error" | "not_configured";

/** Why a platform source cannot run, as data: the UI renders the code, never the English `reason` (#2434). */
export type CtemPlatformSourceReasonCode =
  | "no_run_as"
  | "run_as_inactive"
  | "run_as_no_integration"
  | "no_webhook_secret"
  | "no_token"
  | "integration_not_found"
  | "organization_context_missing"
  | "objects_not_removed"
  | "not_provisioned_yet"
  | "trigger_missing"
  | "trigger_not_watching"
  | "no_answer"
  | "no_organization_monitored"
  | "read_failed"
  | "read_failed_ask"
  | "read_failed_untold"
  | "calls_refused"
  | "calls_refused_ask"
  | "provider_error";

/** One platform signal source on one integration (`GET /ctem-signals/sources`, dev-docs/ctem-signals.md 4bis). */
export interface CtemPlatformSource {
  /** `null` until it is switched on once. */
  id: string | null;
  provider: string;
  kind: "listener" | "pir_playbook";
  integration_id: string;
  integration_name: string;
  integration_connected: boolean;
  enabled: boolean;
  run_as_user_id: string | null;
  status: CtemPlatformSourceStatus;
  reason: string | null;
  reason_code: CtemPlatformSourceReasonCode | null;
  reason_params: Record<string, string>;
  checked_at: string | null;
  /** What fixes the reason and where (#2637); `null` when there is no reason. */
  fix?: string | null;
  fix_route?: string | null;
  /** The objects it holds in its platform (#2583 point 2), for the Open in links. */
  objects?: CtemPlatformSourceObject[];
  /** The platform's web UI host, `null` when the integration stores none. */
  integration_url?: string | null;
  /** The trigger paths it feeds (#2583 point 6): turning it off stops them all. */
  feeds?: { path: string; label: string }[];
  /** The objects the fleets provisioned on the same integration, listed apart with their owner (#2640); on the listener row only. */
  fleet_objects?: CtemPlatformSourceObject[];
  /** OpenCTI only: the legacy Threat response objects XTM One still holds on this integration (#2627). */
  legacy_pending?: number;
}

/** One object a platform source provisioned: a notifier, a trigger or a playbook, by its id there. */
export interface CtemPlatformSourceObject {
  kind: "notifier" | "trigger" | "playbook";
  id: string;
  /** Its name in its platform ("XTM One - Signals - ... - Trigger"); empty when not known. */
  name?: string;
  /** Who owns it: "Signals" for a source's own objects, else the fleet or desk that provisioned it (#2640). */
  owner?: string;
  /** The module event a per-event trigger listens to. */
  event?: string;
  /** The other owners that keep their own trigger on the same module event (#2640). */
  shared_with?: string[];
  /** The trigger path a per-path object serves (the PIR playbooks, #2627), and its label. */
  path?: string;
  path_label?: string;
}

/** The platform signal sources. Every CTEM right reads it; writes are administrators only (#5130). */
export function useCtemPlatformSources(enabled = true) {
  return useQuery<{ sources: CtemPlatformSource[] }>({
    queryKey: ["ctem-signals", "platform-sources"],
    queryFn: () => api.get("/ctem-signals/sources"),
    enabled,
    retry: false,
    throwOnError: false,
  });
}

/** Switch a source on as a run-as user: provisioned at once, or refused with `detail: {code, params, message}`. */
export function useEnableCtemPlatformSource() {
  const qc = useQueryClient();
  return useMutation<CtemPlatformSource, Error, { provider: string; kind: string; integration_id: string; run_as_user_id: string }>({
    mutationFn: (body) => api.post("/ctem-signals/sources/enable", body),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One integration of the legacy OpenCTI objects report (`POST /ctem-signals/sources/legacy-opencti-objects`). */
export interface CtemLegacyOpenctiReport {
  integration_id: string;
  objects?: { kind: string; id: string; name: string }[];
  removed?: number;
  errors?: string[];
  error?: string;
}

/** List (dry run) or remove the legacy Threat response objects left in OpenCTI (#2583 point 4). Administrators only. */
export function useRemoveLegacyOpenctiObjects() {
  const qc = useQueryClient();
  return useMutation<{ dry_run: boolean; integrations: CtemLegacyOpenctiReport[] }, Error, { dryRun: boolean }>({
    mutationFn: ({ dryRun }) => api.post(`/ctem-signals/sources/legacy-opencti-objects?dry_run=${dryRun}`, {}),
    onSettled: (_data, _error, { dryRun }) => {
      if (!dryRun) void qc.invalidateQueries({ queryKey: ["ctem-signals"] });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Switch a source off: what it provisioned in the source platform is removed. */
export function useDisableCtemPlatformSource() {
  const qc = useQueryClient();
  return useMutation<CtemPlatformSource, Error, string>({
    mutationFn: (id) => api.post(`/ctem-signals/sources/${encodeURIComponent(id)}/disable`, {}),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One integration of a finding source and its intake (`GET /exposure-findings/intake`, dev-docs/exposure-findings.md, #4640). */
export interface ExposureIntakeIntegration {
  integration_id: string;
  provider: string;
  name: string;
  /** The integration's own status (`connected`, `error`...); absent from an older API. */
  status?: string;
  /** Intake on: the integration is read and its findings kept; off: never read, its deliveries keep nothing. */
  enabled: boolean;
  /** The kinds of finding its provider produces (vulnerability, code_flaw, secret, exposure, misconfiguration). */
  kinds?: string[];
  /** The trigger paths its provider can feed. */
  paths?: string[];
  /** Its open findings seen in the last 30 days. */
  findings_30d?: number;
  last_seen_at?: string | null;
}

/** The integrations of every finding source with their intake switch, administrators only (#4640). */
export function useExposureIntake(enabled = true) {
  return useQuery<{ integrations: ExposureIntakeIntegration[] }>({
    queryKey: ["exposure-findings", "intake"],
    queryFn: () => api.get("/exposure-findings/intake"),
    enabled,
    retry: false,
    throwOnError: false,
  });
}

/** A destination module's card state, read live (#4787): its connection, the module's support of the push, the switch and the pause. */
export type DestinationModuleState = "not_connected" | "unreachable" | "not_supported" | "off" | "on" | "paused";

/** The `finding_*` filters of a module's push (#4787). */
export interface DestinationFindingFilters {
  finding_kinds?: string[];
  finding_providers?: string[];
  finding_severities?: string[];
  finding_kev?: boolean;
  finding_min_cvss?: number;
  finding_min_epss?: number;
  /**
   * #5136 asset scope (Sam, 12 Dec 2026), replacing the #5062 cases-only box: `all` every finding the filters select,
   * `inventory` (the default) those on an inventory asset, case or not, `cases` those of them that opened a case.
   */
  finding_scope?: "all" | "inventory" | "cases";
  /** OpenCTI only (#4944): the marking definitions (STIX ids) set on every object of the push. */
  markings?: string[];
  /** OpenCTI only (UX r1 B1 on #4961): the label of each saved marking, by STIX id, as the dialog read it. */
  marking_labels?: Record<string, string>;
}

/** Why a destination's run found nothing (#5136, `explain_zero`): the open findings, then what each filter removed. */
export interface DestinationZero {
  layer_open?: number;
  removed_by?: Record<string, number>;
  biggest?: string;
  /** #5173: the providers the Sources filter left out, with their open findings, largest first. */
  removed_providers?: Record<string, number>;
}

/** The last run of a destination (`destination_view` of backend/app/services/exposure_distribution.py). */
export interface DestinationRun {
  sync_id: string;
  state: string;
  pushed: number;
  withdrawn: number;
  rejected: number;
  /** The findings the filters matched on the last run, already pushed or not (#4944); null when not counted. */
  matched?: number | null;
  /** The last run's read stopped at its time budget, so it withdrew nothing (#5533). */
  partial?: boolean;
  /** #5533: the findings that read left for the next run (0 when it read them all). */
  waiting?: number;
  /** #5062: the findings the card's filters selected before the module's own rules; null when not counted. */
  in_scope?: number | null;
  /** #5062: the findings in scope that stayed home, per reason (`asset_not_pushed`, `no_cve`, `not_a_case`...). */
  skipped?: Record<string, number>;
  /** #5136: why a run found nothing in scope, null when it found something or before the first explained zero. */
  zero?: DestinationZero | null;
  error: string;
  /**
   * Why the last run failed, by kind (the OpenCTI bundles push classifies it): the card names the Integrations fix for
   * every kind but `timeout` and `overload`. Absent: not classified (the fix is named).
   */
  error_kind?: "timeout" | "overload" | "auth" | "connection" | "other" | "" | null;
  /** The bundles of the last run that failed and the bundles it sent, when the module pushes by bundle. */
  bundles_failed?: number | null;
  bundles_total?: number | null;
  /** The error of each failed bundle, as the module answered it. */
  bundle_errors?: { bundle: string; error: string; at?: string | null }[];
  /** What the last run sent: objects and bytes, by source and by kind (OpenCTI bundles push). */
  volume?: { objects: number; bytes: number; by_source?: Record<string, number>; by_kind?: Record<string, number> } | null;
  last_run_at: string | null;
  last_success_at: string | null;
  /** #5592: a run a worker restart cut, when; the counts above stay the last run that finished. */
  interrupted_at?: string | null;
  /** #5592: when the run cut by a restart, or a failed run, is tried again. */
  retry_at?: string | null;
  purged_providers: string[];
  /** #5267: the last runs (at most 12), oldest first, for the card's charts. */
  history?: DestinationRunPoint[];
}

/** One past run of a destination (#5267, `history` of `destination_view`). */
export interface DestinationRunPoint {
  at: string;
  pushed: number;
  rejected: number;
  withdrawn: number;
  failed: boolean;
}

/** One card of the Destinations tab (`GET /exposure-findings/destination-modules`, #4787). */
export interface DestinationModuleView {
  module: "opencrq" | "opencti" | "openaev";
  state: DestinationModuleState;
  /** Why the module did not answer its capability read (state `unreachable`), "" otherwise. */
  unreachable_cause?: string;
  /** The finding kinds this module accepts. */
  kinds: string[];
  /** Whether the dialog offers the `finding_*` filters (every module since #4944). */
  filterable: boolean;
  /** OpenCTI (#4944): the dialog also sets the markings of what is pushed. */
  markings_choosable?: boolean;
  sync_id: string | null;
  run_as_user_id: string | null;
  filters: DestinationFindingFilters;
  /** OpenCTI (UX r1 B1 on #4961): the saved markings with their saved label ("" when none was saved). */
  saved_markings?: { id: string; label: string }[];
  destination: DestinationRun | null;
  /** #5058: a run of the destination queued (Sync now, a save) or running, null otherwise; the cards poll while set. */
  run_status?: "queued" | "running" | null;
  /** #5592: a queued run waits behind the run of this destination (its platform name), null when none runs. */
  waiting_for?: string | null;
}

/** How often the cards are read again while a destination run is queued or running (#5058). */
const DESTINATION_RUN_POLL_MS = 3000;

/** What enabling would push and withdraw (`POST .../preview`, planned with apply=false). */
export interface DestinationPreview {
  state: "ok" | "error" | "not_supported";
  push: number;
  withdraw: number;
  error: string;
}

/** One OpenCTI marking definition the push can set (`id` is its STIX id). */
export interface OpenCtiMarking {
  id: string;
  label: string;
  type: string;
}

/** The OpenCTI marking definitions the run-as user reaches, administrators only (#4944). */
export function useOpenCtiDestinationMarkings(runAsUserId: string, enabled = true) {
  return useQuery<{ markings: OpenCtiMarking[] }>({
    queryKey: ["exposure-findings", "destination-modules", "opencti", "markings", runAsUserId],
    queryFn: () => api.get(`/exposure-findings/destination-modules/opencti/markings?run_as_user_id=${encodeURIComponent(runAsUserId)}`),
    enabled: enabled && runAsUserId !== "",
    retry: false,
    throwOnError: false,
  });
}

/** The three destination modules with their live state. Every CTEM right reads it; writes are administrators only (#5130). */
export function useDestinationModules(enabled = true) {
  return useQuery<{ modules: DestinationModuleView[]; not_supported_text: string; layer_providers?: Record<string, number> }>({
    queryKey: ["exposure-findings", "destination-modules"],
    queryFn: () => api.get("/exposure-findings/destination-modules"),
    // An answer without modules (an older backend, a stub) reads as no card state, never a crash of the page.
    // #5173: layer_providers, the open findings per provider key, is what the Sources choices list with counts.
    select: (data) => ({
      modules: Array.isArray(data?.modules) ? data.modules : [],
      not_supported_text: data?.not_supported_text ?? "",
      layer_providers: data?.layer_providers && typeof data.layer_providers === "object" ? data.layer_providers : {},
    }),
    enabled,
    retry: 1,
    // #5058: while a run is queued or running the cards are read again, so its result shows without a reload.
    refetchInterval: (query) => {
      const modules = (query.state.data as { modules?: DestinationModuleView[] } | undefined)?.modules;
      return Array.isArray(modules) && modules.some((m) => m.run_status) ? DESTINATION_RUN_POLL_MS : false;
    },
    throwOnError: false,
  });
}

interface DestinationBody {
  module: string;
  run_as_user_id: string;
  filters: DestinationFindingFilters;
}

/** Plan the module's next run with these filters, nothing written (#4787). */
export function usePreviewDestination() {
  return useMutation<DestinationPreview, Error, DestinationBody>({
    mutationFn: ({ module, ...body }) => api.post(`/exposure-findings/destination-modules/${module}/preview`, body),
  });
}

/** Enable the findings push to a module, or change its filters and run-as (#4787). */
export function useEnableDestination() {
  const qc = useQueryClient();
  return useMutation<DestinationModuleView, Error, DestinationBody>({
    mutationFn: ({ module, ...body }) => api.post(`/exposure-findings/destination-modules/${module}/enable`, body),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["exposure-findings"] }),
  });
}

/** Pause, resume or disable (withdraw what was pushed) a module's findings push (#4787). */
export function useSwitchDestination() {
  const qc = useQueryClient();
  return useMutation<DestinationModuleView, Error, { module: string; action: "pause" | "resume" | "disable" }>({
    mutationFn: ({ module, action }) => api.post(`/exposure-findings/destination-modules/${module}/${action}`, {}),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["exposure-findings"] }),
  });
}

/** Queue a destination's run now, outside its schedule (#5058); answers the card with its run_status. */
export function useSyncDestinationNow() {
  const qc = useQueryClient();
  return useMutation<DestinationModuleView, Error, { module: string }>({
    mutationFn: ({ module }) => api.post(`/exposure-findings/destination-modules/${module}/sync-now`, {}),
    // A refusal reads the cards again too: a destination paused or switched off elsewhere shows its true state.
    onSettled: () => void qc.invalidateQueries({ queryKey: ["exposure-findings"] }),
    // The card toasts the server's reason itself (a 409 "paused: resume it first"): one toast, never two.
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Purge one source's findings from a destination, or restore them (#4645). */
export function usePurgeDestinationSource() {
  const qc = useQueryClient();
  return useMutation<DestinationRun, Error, { syncId: string; provider: string; restore: boolean }>({
    mutationFn: ({ syncId, provider, restore }) =>
      api.post(`/exposure-findings/destinations/${syncId}/${restore ? "restore" : "purge"}`, { provider }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["exposure-findings"] }),
  });
}

/** One source of a provider in the signal catalog (#4686): its key, the kind it produces and the paths it can feed. */
interface CtemCatalogSource {
  source_key: string;
  kind: string;
  paths: string[];
  /** The paths it feeds by default: the Add source dialog ticks them. */
  suggested_paths: string[];
}

/** A provider that produces signals (`GET /ctem-signals/added-sources/catalog`, #4686). */
export interface CtemCatalogProvider {
  provider: string;
  /** false: the provider is added without an integration (a platform pass). */
  needs_integration: boolean;
  kinds: string[];
  /** #7468: every item it can produce, signals then inventory (`produced-items.ts`). */
  produces?: string[];
  paths: string[];
  sources: CtemCatalogSource[];
}

/** One destination a finding is pushed to (`GET /exposure-findings/destinations`, `destination_view` of exposure_distribution.py). */
export interface ExposureDestination {
  sync_id: string;
  /** The module it pushes to (`opencrq`, `opencti`, `openaev`). */
  destination: string;
  /** Switched on and not paused. */
  enabled: boolean;
  /** `ok`, `error`, `never_run` or `not_supported`. */
  state: string;
  last_run_at: string | null;
  last_success_at: string | null;
}

/**
 * Whether a configured source can give each score the policy may ask for (#7563): `false` is not evaluated.
 * `scoring_off`: the company-managed integration connected with its signal scoring off, null when there is none.
 */
export function useScoreCriteria(enabled = true) {
  return useQuery<{ cvss: boolean; epss: boolean; scoring_off?: { id: string; name: string } | null }>({
    queryKey: ["ctem-signals", "score-criteria"],
    queryFn: () => api.get("/ctem-signals/score-criteria"),
    enabled,
    // Read again on each visit: the note sends the administrator to change what it says.
    staleTime: 0,
    retry: false,
    throwOnError: false,
  });
}

/** The destinations findings are pushed to. Every CTEM right reads it; writes are administrators only (#5130). */
export function useExposureDestinations(enabled = true) {
  return useQuery<{ destinations: ExposureDestination[] }>({
    queryKey: ["exposure-findings", "destinations"],
    queryFn: () => api.get("/exposure-findings/destinations"),
    enabled,
    retry: false,
    throwOnError: false,
  });
}

/** One finding a source produced (`GET /exposure-findings/by-source`, `exposure_findings.to_dict` plus its case, #5213). */
export interface ExposureFindingRow {
  id: string;
  source_provider: string;
  integration_id: string | null;
  asset_key: string;
  finding_key: string;
  /** What the finding is, its asset aside (#5242): the CVE and version, the port and service, the check. */
  main_value?: string;
  /** The title without the `on <asset>` its source appends (#5245). */
  title_bare?: string;
  /** `vulnerability`, `code_flaw`, `secret`, `misconfiguration` or `exposure`. */
  kind: string;
  severity: string | null;
  cvss: number | null;
  kev: boolean | null;
  /** `open` or `fixed`. */
  state: string;
  /** When its source stopped reporting it (#5287); null while open. */
  fixed_at: string | null;
  /** When it left the open state, whatever it ended in (#6858). */
  ended_at?: string | null;
  title: string | null;
  source_link: string | null;
  /** #7485: where it opens at its source, and what that page is; null when no address is reliable. */
  source_page?: { url: string; opens: "record" | "device" } | null;
  trigger_path: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  /** The case its signal joined, else null. */
  case: { id: string; title: string; state: string } | null;
  /** The rest of `exposure_findings.to_dict`, read by the finding detail dialog (#5293). */
  epss?: number | null;
  fix_available?: boolean | null;
  installed_version?: string | null;
  fixed_version?: string | null;
  /** The affected software as its source names it (#5293). */
  software_vendor?: string | null;
  software_product?: string | null;
  /** #5293: a package's ecosystem (`npm`, `pip`) and Package URL, when its source names them. */
  software_ecosystem?: string | null;
  software_purl?: string | null;
  /** #5293: the software it hits, readable (`Google Chrome`); null: none named. */
  software?: string | null;
  cwes?: string[] | null;
  identity_keys?: string[] | null;
  /** #5596: the inventory asset it sits on, else null (never the source's raw key). */
  asset_id?: string | null;
  asset_name?: string | null;
  /** #5596: every case its signals joined (the finding page); `case` is the first of them. */
  cases?: { id: string; title: string; state: string }[];
  external_id?: string | null;
  /** #5596: its page in OpenCRQ when a findings destination pushed it there (the finding page only). */
  opencrq?: { url: string } | null;
  /** Its page in OpenAEV when OpenAEV holds the same CVE finding on the same asset, read as the viewer. */
  openaev?: { url: string } | null;
}

/** The page of one finding (#5596): `/ctem/findings/:id`. */
export function findingPath(id: string): string {
  return `/ctem/findings/${encodeURIComponent(id)}`;
}

/** One finding for its page (`GET /exposure-findings/{id}`, #5596): the row, its asset and every case. */
export function useExposureFinding(id: string | undefined) {
  return useQuery<ExposureFindingRow>({
    queryKey: ["exposure-findings", "one", id],
    queryFn: () => api.get(`/exposure-findings/${encodeURIComponent(id ?? "")}`),
    enabled: !!id,
    retry: false,
    throwOnError: false,
  });
}

/** The findings of one case (`GET /ctem-cases/{id}/findings`, #5596), open first. */
export function useCaseFindings(caseId: string | undefined) {
  return useQuery<{ findings: ExposureFindingRow[]; total: number }>({
    queryKey: ["exposure-findings", "case", caseId],
    queryFn: () => api.get(`/ctem-cases/${encodeURIComponent(caseId ?? "")}/findings`),
    enabled: !!caseId,
    retry: false,
    throwOnError: false,
  });
}

/** The query of one source's Findings table: its filter, its server sort and its page. */
export interface ExposureSourceFindingsQuery {
  provider: string;
  integrationId: string;
  q: string;
  states: string[];
  kinds: string[];
  severities: string[];
  sort: string;
  direction: "asc" | "desc";
  offset: number;
  limit: number;
}

/** The URL of one page of a source's findings; shared by the page read and the full Export. */
export function exposureSourceFindingsUrl(query: ExposureSourceFindingsQuery): string {
  const params = new URLSearchParams({
    provider: query.provider,
    integration_id: query.integrationId,
    sort: query.sort,
    direction: query.direction,
    offset: String(query.offset),
    limit: String(query.limit),
  });
  if (query.q) params.set("q", query.q);
  query.states.forEach((v) => params.append("state", v));
  query.kinds.forEach((v) => params.append("kind", v));
  query.severities.forEach((v) => params.append("severity", v));
  return `/exposure-findings/by-source?${params.toString()}`;
}

/** One page of the findings a source produced (#5213). Every CTEM right reads it (#5130). */
export function useExposureSourceFindings(query: ExposureSourceFindingsQuery, enabled = true) {
  return useQuery<{ findings: ExposureFindingRow[]; total: number }>({
    queryKey: ["exposure-findings", "by-source", query],
    queryFn: () => api.get(exposureSourceFindingsUrl(query)),
    enabled: enabled && !!query.provider,
    placeholderData: keepPreviousData,
    retry: false,
    throwOnError: false,
  });
}

/** #7468: one signal item a source produces, with the signals of this source alone. */
export interface CtemProducedSignal {
  item: string;
  /** The trigger paths it is read on. */
  paths: string[];
  /** false: the source can produce it and feeds none of its paths today. */
  on: boolean;
  /** #7522: false when the source cannot feed it: only signals recorded another way are on it, nothing turns it on. */
  can_feed?: boolean;
  /** null: not read, never zero. */
  signals_30d: number | null;
  /** #7522: how many of them an agent recorded. */
  agents_30d?: number | null;
  last_signal_at: string | null;
}

/** One signal source a person added (`GET /ctem-signals/added-sources`, #4686). */
export interface CtemAddedSource {
  provider: string;
  /** The integration, `oauth_default`, a webhook source id, or "" for a provider that takes none. */
  integration_id: string;
  name: string;
  /** The integration's own status (`connected`, `error`...), "" when it has none. */
  status: string;
  /** Paused: intake off, its routes and destinations kept. */
  paused: boolean;
  /**
   * The state the Sources tab shows and filters on, computed by the API (`unrouted`: it feeds no trigger path;
   * `pass_not_set_up`: fed only by a scheduled pass that does not run on its integration; `no_organization`: every
   * path it feeds waits for an organization to be monitored).
   */
  state: "reading" | "paused" | "error" | "not_connected" | "pass_not_set_up" | "no_organization" | "unrouted";
  /** The keys of `produces` then `inventory`: what the Produces filter matches. */
  kinds: string[];
  /** #7468: the signal items it produces, each on or off with its own count. */
  produces?: CtemProducedSignal[];
  /** #7468: the inventory items it can feed; `on`: fed today. */
  inventory?: { item: string; on: boolean }[];
  /** #7468: its own signals per trigger path; a path with none is absent. */
  signals_by_path?: Record<string, { signals_30d: number; last_signal_at: string | null }>;
  /** #7468: true when its signals could not be read in time: every count of them is null. */
  signals_unread?: boolean;
  /**
   * #5598: the signals it delivered recorded in the last 30 days (the Overview's window and definition), absent from
   * an older API; 0 when the caller reads no signal.
   */
  signals_30d?: number | null;
  /** #5598: its newest signal's last sighting, null when none in 30 days. */
  last_signal_at?: string | null;
  /** Its open findings seen in the last 30 days. */
  findings_30d: number;
  /** Its last sighting, null when none in 30 days. */
  last_seen_at: string | null;
  /** `person` or `migration` (written at upgrade from the routes effective then). */
  origin: string;
  created_by: string | null;
  created_at: string | null;
  /** The trigger paths a route of this source feeds. */
  paths: string[];
  /** The paths of `paths` the path settings take this source off: routed there, it records nothing (Not used here). */
  excluded_paths?: string[];
  /** #5219: its findings reader's last run on that integration; null when no reader ran (never "0, no error"). */
  last_run?: FindingsReaderRun | null;
  /** #7523: its signed calls refused since when, and the last one, none accepted since; null when they are not. */
  refused_calls?: { since: string; last_at: string } | null;
  /** #5219: what a finding on no inventory asset does; `match_only` unless set to `create`. */
  assets_from_findings?: AssetsFromFindings;
  /** #5219: its provider has a findings reader of its own, apart from every inventory sync (the option applies). */
  findings_reader?: boolean;
  /** #6858: how its findings close: a read of them all, an hourly check of each at the source, or never; empty: not said. */
  findings_close?: "read" | "check" | "none" | "";
  /** #6858: the last hourly check of its findings; null when none ran. */
  last_check?: { finished_at: string; error: string } | null;
  /** #7332: the last daily read of its cryptographic inventory; `reason`: why it was not made, when the page has its own words for it. Null when none ran. */
  crypto_read?: { finished_at: string; error: string; reason?: "" | "no_account" | "outdated" | "unexpected" } | null;
}

/** #5219: a source's "Assets from findings" option. */
export type AssetsFromFindings = "match_only" | "create";

/**
 * #5219: the last run of a source's findings reader (`exposure_findings.run_status`): rows read, kept and skipped,
 * then, once its findings reached the inventory, those matched on an asset, those on none and the assets the
 * option created and removed (absent when the run stopped before that step).
 */
interface FindingsReaderRun {
  started_at: string;
  finished_at: string;
  read: number;
  written: number;
  skipped: number;
  error: string;
  matched?: number;
  unmatched?: number;
  assets_created?: number;
  assets_removed?: number;
}

/** #5219: set one source's "Assets from findings" option, applied at its next read (administrators only). */
export function useSetAssetsFromFindings() {
  const qc = useQueryClient();
  return useMutation<unknown, Error, { integrationId: string; mode: AssetsFromFindings }>({
    mutationFn: ({ integrationId, mode }) =>
      api.put(`/exposure-findings/intake/${encodeURIComponent(integrationId)}/assets-from-findings`, { mode }),
    onSettled: () => invalidateSources(qc),
    meta: { suppressGlobalErrorToast: true },
  });
}

export interface CtemAddedSourcesQuery {
  q?: string;
  /** The providers kept (the Provider filter is multi-select). */
  providers?: readonly string[];
  /** The row states kept (`reading`, `paused`, `error`, `not_connected`, `unrouted`). */
  states?: readonly string[];
  /** With one provider: the one source of that integration (a source page reads its source by key). */
  integrationId?: string;
  /** The kinds of finding kept. */
  kinds?: readonly string[];
  /** `key:asc|desc`: name, kinds, paths, findings, last_seen, last_read, state, created. */
  sort?: string;
  offset: number;
  limit: number;
}

export interface CtemSourceRef {
  provider: string;
  integration_id: string;
}

export interface CtemRouteRef {
  trigger_path: string;
  source_key: string;
  integration_id: string;
}

/** The providers that produce signals, for the Add source dialog (#4686). Every CTEM right reads it; writes are administrators only (#5130). */
export function useCtemSourceCatalog(enabled = true) {
  return useQuery<{ providers: CtemCatalogProvider[] }>({
    queryKey: ["ctem-signals", "added-sources", "catalog"],
    queryFn: () => api.get("/ctem-signals/added-sources/catalog"),
    enabled,
    staleTime: 5 * 60_000,
    retry: 1,
    throwOnError: false,
  });
}

/** One page of the added signal sources, searched, filtered and paged on the server (#4686). Every CTEM right reads it; writes are administrators only (#5130). */
export function useCtemAddedSources(query: CtemAddedSourcesQuery, enabled = true) {
  const params = new URLSearchParams({ offset: String(query.offset), limit: String(query.limit) });
  if (query.q?.trim()) params.set("q", query.q.trim());
  for (const provider of query.providers ?? []) params.append("provider", provider);
  for (const state of query.states ?? []) params.append("state", state);
  for (const kind of query.kinds ?? []) params.append("kind", kind);
  if (query.integrationId !== undefined) params.set("integration_id", query.integrationId);
  if (query.sort) params.set("sort", query.sort);
  return useQuery<{ total: number; offset: number; limit: number; sources: CtemAddedSource[] }>({
    queryKey: ["ctem-signals", "added-sources", "list", params.toString()],
    queryFn: () => api.get(`/ctem-signals/added-sources?${params.toString()}`),
    enabled,
    placeholderData: keepPreviousData,
    retry: 1,
    throwOnError: false,
  });
}

/** The page size of the added sources API (`limit` le=200 in backend/app/api/v1/ctem_signals.py). */
const ADDED_SOURCES_PAGE = 200;

/**
 * Every added signal source, read 200 at a time until the total (#4756 review): the routing matrix lists every source
 * and rebuilds a provider-wide route from the whole list, never from one page of the Sources table.
 */
export async function readEveryAddedSource(): Promise<CtemAddedSource[]> {
  const out: CtemAddedSource[] = [];
  for (let offset = 0; ; offset += ADDED_SOURCES_PAGE) {
    const page: { total: number; sources: CtemAddedSource[] } = await api.get(
      `/ctem-signals/added-sources?offset=${offset}&limit=${ADDED_SOURCES_PAGE}&sort=name%3Aasc`,
    );
    out.push(...page.sources);
    if (page.sources.length === 0 || out.length >= page.total) return out;
  }
}

/** Every added signal source, unfiltered and unpaged, for the routing matrix (#4686 slice 3c) and the Add source dialog (#6853). Every CTEM right reads it; writes are administrators only (#5130). */
export function useEveryCtemAddedSource(enabled = true) {
  return useQuery<CtemAddedSource[]>({
    queryKey: ["ctem-signals", "added-sources", "every"],
    queryFn: readEveryAddedSource,
    enabled,
    retry: 1,
    throwOnError: false,
  });
}

function invalidateSources(qc: ReturnType<typeof useQueryClient>) {
  void qc.invalidateQueries({ queryKey: ["ctem-signals"] });
  void qc.invalidateQueries({ queryKey: ["exposure-findings"] });
}

/** What adding sources wrote: the sources this call added, and why their routes were not written (null: they were). */
interface AddedCtemSources {
  sources: CtemSourceRef[];
  routesError: string | null;
}

/**
 * Add signal sources, then the routes the person picked (#4686): one call per write, the routes only once the
 * sources are added, so a refused source writes no route. `routesOf` builds the routes of the sources this call
 * added: one that was already there keeps its own, never a path a person took it off (#6853). A refused route write is
 * answered, not thrown: the sources are added by then.
 */
export function useAddCtemSources() {
  const qc = useQueryClient();
  return useMutation<AddedCtemSources, Error, { sources: CtemSourceRef[]; routesOf: (added: CtemSourceRef[]) => CtemRouteRef[] }>({
    mutationFn: async ({ sources, routesOf }) => {
      const out = await api.post<{ added: number; sources: CtemSourceRef[] }>("/ctem-signals/added-sources", { sources });
      const routes = routesOf(out.sources);
      if (routes.length === 0) return { sources: out.sources, routesError: null };
      try {
        await api.post("/ctem-signals/routes", { routes });
      } catch (err) {
        return { sources: out.sources, routesError: err instanceof Error ? err.message : String(err) };
      }
      return { sources: out.sources, routesError: null };
    },
    onSettled: () => invalidateSources(qc),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Pause (intake off, routes kept), resume or remove (routes removed with them) added sources (#4686). */
export function useChangeCtemSources() {
  const qc = useQueryClient();
  return useMutation<Record<string, number>, Error, { action: "pause" | "resume" | "remove"; sources: CtemSourceRef[] }>({
    mutationFn: ({ action, sources }) => api.post(`/ctem-signals/added-sources/${action}`, { sources }),
    onSettled: () => invalidateSources(qc),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One stored signal route (`GET /ctem-signals/routes`, #4686): `integration_id` "" covers every integration. */
export interface CtemSignalRoute extends CtemRouteRef {
  origin: string;
  created_by: string | null;
  created_at: string | null;
}

/** The explicit signal routes of the organization (#4686). Every CTEM right reads it; writes are administrators only (#5130). */
export function useCtemSignalRoutes(enabled = true) {
  return useQuery<{ routes: CtemSignalRoute[] }>({
    queryKey: ["ctem-signals", "routes"],
    queryFn: () => api.get("/ctem-signals/routes"),
    enabled,
    retry: 1,
    throwOnError: false,
  });
}

/**
 * Change the routes of a path (#4686): the removals first, then the additions, so replacing a route that covers every
 * integration by one route per remaining integration never leaves the path with both.
 */
export function useChangeCtemRoutes() {
  const qc = useQueryClient();
  return useMutation<{ removed: number; added: number }, Error, { remove: CtemRouteRef[]; add: CtemRouteRef[] }>({
    mutationFn: async ({ remove, add }) => {
      const removed = remove.length ? (await api.post<{ removed: number }>("/ctem-signals/routes/remove", { routes: remove })).removed : 0;
      const added = add.length ? (await api.post<{ added: number }>("/ctem-signals/routes", { routes: add })).added : 0;
      return { removed, added };
    },
    onSettled: () => invalidateSources(qc),
    meta: { suppressGlobalErrorToast: true },
  });
}

/**
 * Use a source on one trigger path, or take it off (#6987). The answer's `used` is the state the server read back, not
 * the one asked for. Settles once the paths are read again, so the switch and the message agree.
 */
export function useSetCtemSourceUse() {
  const qc = useQueryClient();
  return useMutation<{ used: boolean }, Error, { trigger_path: string; source_key: string; used: boolean }>({
    mutationFn: (body) => api.post("/ctem-signals/routes/use", body),
    onSettled: async () => {
      // The profile too: its lists may have changed, and a later save must not send the older ones back.
      void qc.invalidateQueries({ queryKey: ["organization"], exact: true });
      invalidateSources(qc);
      await qc.refetchQueries({ queryKey: ["ctem-signals", "paths"], type: "active" });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One step of a purge job (#2528): pause, purge, resync, resume. */
export type CtemSignalPurgeStepState = "pending" | "running" | "done" | "failed" | "skipped";

export interface CtemSignalPurgeJob {
  id: string;
  state: "running" | "done" | "failed";
  resync: boolean;
  step: "pause" | "purge" | "resync" | "resume";
  steps: Record<"pause" | "purge" | "resync" | "resume", { state: CtemSignalPurgeStepState; counts: Record<string, unknown> }>;
  error: string | null;
  /** The job stopped before its end, its process restarted (#2539): read back failed, a new purge can start. */
  interrupted?: boolean;
  /** With interrupted: signal intake is still paused (its pause key not yet expired); false: intake runs again. */
  intake_paused?: boolean;
  started_at: string;
  finished_at: string | null;
}

/** One resync route of the purge (#2578): a world type, an inside source or a pass, with its default window. */
export interface CtemSignalResyncRoute {
  key: string;
  group: "world" | "inside" | "pass";
  /** English, translated by the dialog. */
  label: string;
  /** Days; null: no age limit. */
  default: number | null;
  /** False for a pass (it reads the current state) and for a route the resync does not read. */
  windowed: boolean;
  /** True for a route or pass the dialog may untick (#2745); false for an info row. */
  selectable?: boolean;
  /** Why the resync does not read this route (English, translated by the dialog); null otherwise. */
  note?: string | null;
}

/** The resync's outcome on one route (#2578), from `steps.resync.counts.routes`. */
export interface CtemSignalResyncRouteResult {
  window_days: number | null;
  /** The window in hours (#2745); null: no age limit. */
  window_hours?: number | null;
  read?: number;
  recorded?: number;
  errors?: string[];
  skipped?: string;
  error?: string;
  note?: string;
  capped?: boolean;
}

export interface CtemSignalPurgeInfo {
  counts: { signals: number; cases: number };
  confirm_word: string;
  resync_routes: CtemSignalResyncRoute[];
  resync_max_days: number;
  job: CtemSignalPurgeJob | null;
}

/** What a purge would delete now and the running or last job (administrators only); polled while a job runs. */
export function useCtemSignalPurge(enabled: boolean) {
  return useQuery<CtemSignalPurgeInfo>({
    queryKey: ["ctem-signals", "purge"],
    queryFn: () => api.get("/ctem-signals/purge"),
    enabled,
    refetchInterval: (query) => (query.state.data?.job?.state === "running" ? 2000 : false),
  });
}

/** Start the purge of every signal (#2528): 422 without the word, 409 while a job runs. */
export function useStartCtemSignalPurge() {
  const qc = useQueryClient();
  return useMutation<
    { job: CtemSignalPurgeJob },
    Error,
    {
      confirm: string;
      resync: boolean;
      resync_windows?: Record<string, number | null>;
      /** Per route or pass (#2745): ticked or not, the window and its unit. */
      resync_sources?: Record<string, { enabled: boolean; window?: number | null; unit?: "days" | "hours" }>;
    }
  >({
    mutationFn: (body) => api.post("/ctem-signals/purge", body),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-signals", "purge"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** A dimension `GET /ctem-signals/counts` groups by (`COUNT_DIMENSIONS` of `services/ctem/signals/signals.py`). */
export type CtemSignalCountDimension = "trigger_path" | "state" | "reason_code" | "source" | "lens" | "recorded_day" | "recorded_hour";

/**
 * One row of the counts: the value of each dimension asked, and its count. Grouped by source, `providers` names each
 * provider of the stored source (#6855), absent from an older API.
 */
export type CtemSignalCountRow = Partial<Record<CtemSignalCountDimension, string | null>> & { count: number; providers?: string[] };

/**
 * The signals the caller sees, counted by the dimensions given (the home exposure funnel, #4492). `poll: false` reads
 * once and again on a signal update only (the empty Cases page, #7336).
 */
export function useCtemSignalCounts(groupBy: CtemSignalCountDimension[], recordedSince?: string, { poll = true }: { poll?: boolean } = {}) {
  const params = groupBy.map((d) => `group_by=${d}`);
  if (recordedSince) params.push(`recorded_since=${encodeURIComponent(recordedSince)}`);
  const query = params.join("&");
  return useQuery<{ total: number; group_by: CtemSignalCountDimension[]; rows: CtemSignalCountRow[] }>({
    queryKey: ["ctem-signals", "counts", ...groupBy, recordedSince ?? ""],
    queryFn: () => api.get(`/ctem-signals/counts?${query}`),
    retry: ctemCasesRetry,
    refetchInterval: (q) => poll && ctemCasesPollInterval(q.state.status, q.state.error),
    placeholderData: keepPreviousData,
    throwOnError: false,
  });
}

/**
 * One row of `GET /exposure-findings/by-day` (#5598): the findings first seen on that UTC day, of one kind and provider;
 * `closed` of them no longer open (#5698).
 */
export interface ExposureFindingDayRow {
  day: string;
  kind: string;
  provider: string;
  count: number;
  closed?: number;
}

/** The findings first seen each UTC day since `since`, counts only (#5598, the signals configuration Overview). */
export function useExposureFindingsByDay(since: string) {
  return useQuery<{ rows: ExposureFindingDayRow[] }>({
    queryKey: ["exposure-findings", "by-day", since],
    queryFn: () => api.get(`/exposure-findings/by-day?since=${encodeURIComponent(since)}`),
    retry: false,
    placeholderData: keepPreviousData,
    throwOnError: false,
  });
}

/** The 12 trigger paths with their counts, for the Discovery stage's signals card. */
export function useCtemSignalPaths() {
  return useQuery<{ paths: CtemSignalPath[] }>({
    queryKey: ["ctem-signals", "paths"],
    queryFn: () => api.get("/ctem-signals/paths"),
    retry: ctemCasesRetry,
    refetchInterval: (query) => ctemCasesPollInterval(query.state.status, query.state.error),
    throwOnError: false,
  });
}

/** What a person may do to signals from the Signals page (#1505; `TRIAGE_ACTIONS` in scope_gate_store.py). */
export type CtemSignalTriageAction = "dismiss" | "restore" | "recheck";

/** The body of `POST /ctem-signals/triage`: the selected ids, or every signal one state and path match. */
export interface CtemSignalTriage {
  action: CtemSignalTriageAction;
  ids?: string[];
  filter?: { state?: CtemSignalState; trigger_path?: string };
}

export interface CtemSignalTriageResult {
  matched: number;
  counts: Partial<Record<CtemSignalState | "changed" | "skipped", number>>;
}

/**
 * Dismiss, restore or re-check signals in one call (#1505): the selected ones,
 * or every signal the state filter matches. The lists and counters read again.
 */
export function useTriageCtemSignals() {
  const qc = useQueryClient();
  return useMutation<CtemSignalTriageResult, Error, CtemSignalTriage>({
    mutationFn: (body) => api.post("/ctem-signals/triage", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** The body of `POST /ctem-signals/add-to-inventory`: the selected ids, or every signal one state and path match. */
export type CtemSignalInventoryAdd = Omit<CtemSignalTriage, "action">;

export interface CtemSignalInventoryAddResult {
  matched: number;
  added: { assets: string[]; products: string[]; domains: string[] };
  version: number | null;
  counts: Partial<Record<CtemSignalState | "changed" | "skipped", number>>;
}

/**
 * Add the subjects of unmatched signals to the inventory (#1505, administrators):
 * one profile version, then the gate runs on them again. The lists, counters and
 * the organization context read again.
 */
export function useAddCtemSignalsToInventory() {
  const qc = useQueryClient();
  return useMutation<CtemSignalInventoryAddResult, Error, CtemSignalInventoryAdd>({
    mutationFn: (body) => api.post("/ctem-signals/add-to-inventory", body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["ctem-signals"] });
      void qc.invalidateQueries({ queryKey: ["organization"] });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** The body of `POST /ctem-signals` (`SignalCreate` in backend/app/api/v1/ctem_signals.py). */
export interface CtemSignalCreate {
  trigger_path: string;
  lens?: CtemLens;
  source: { provider: string; external_id?: string };
  subject: { kind: string; ref: string; label?: string };
  observed_at?: string;
  evidence?: Record<string, unknown>;
  dedupe_key?: string;
}

/**
 * Record one signal through the real intake (`POST /ctem-signals`): the
 * reconcile and scope gate run on it and the stream frame shows it moving.
 * Used by "Send a test signal" at the end of the guided setup (#1087).
 */
export function useRecordCtemSignal() {
  const qc = useQueryClient();
  return useMutation<{ created: boolean; signal: CtemSignal }, Error, CtemSignalCreate>({
    mutationFn: (body) => api.post("/ctem-signals", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ctem-signals"] }),
  });
}

/** One inventory asset through which a signal reaches a primary asset (#1979). */
export interface CtemSupportingAsset {
  asset: string;
  software: string;
  through: string;
  through_kind: "asset" | "asset_group" | string;
  source: string;
  roles: string[];
}

export interface CtemSupportingAssetPage {
  primary_asset: string;
  total: number;
  offset: number;
  limit: number;
  /** The order the server applied before cutting the page. */
  sort?: "asset" | "through";
  direction?: "asc" | "desc";
  /** The inventory read was cut at its bounds: the total is a floor. */
  truncated: boolean;
  assets: CtemSupportingAsset[];
}

/** The columns the supporting-assets endpoint orders by (UX r1 B3 on #1995). */
export type CtemSupportingAssetSort = "asset" | "through";

/** One page of the supporting assets of one primary asset a signal reaches, searched by name and sorted on the server (#1979). */
export function useCtemSupportingAssets(
  signalId: string,
  primaryAsset: string,
  page: { search: string; offset: number; limit: number; sort?: CtemSupportingAssetSort; direction?: "asc" | "desc" },
  enabled = true,
) {
  const params = new URLSearchParams({ offset: String(page.offset), limit: String(page.limit) });
  if (page.search) params.set("q", page.search);
  const sort = page.sort ?? "asset";
  const direction = page.direction ?? "asc";
  if (sort !== "asset" || direction !== "asc") {
    params.set("sort", sort);
    params.set("direction", direction);
  }
  return useQuery<CtemSupportingAssetPage>({
    queryKey: ["ctem-signals", "supporting-assets", signalId, primaryAsset, page.search, page.offset, page.limit, sort, direction],
    queryFn: () =>
      api.get(`/ctem-signals/${encodeURIComponent(signalId)}/primary-assets/${encodeURIComponent(primaryAsset)}/supporting-assets?${params}`),
    enabled: enabled && Boolean(signalId && primaryAsset),
    placeholderData: (previous) => previous,
    retry: ctemCasesRetry,
    throwOnError: false,
  });
}

/** One signal; one the caller cannot read is a 404 the loop trace shows as "not available". */
export function useCtemSignal(id: string | undefined) {
  return useQuery<CtemSignal>({
    queryKey: ["ctem-signals", "signal", id],
    queryFn: () => api.get(`/ctem-signals/${id}`),
    enabled: Boolean(id),
    ...notFoundIsOrdinary,
  });
}
