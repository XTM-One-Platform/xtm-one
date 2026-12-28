// SPDX-License-Identifier: Apache-2.0

/**
 * The inbound webhook calls (`/logs/webhook-calls`, administrators): who called, whether the
 * sender was verified, and what the call started. Server mode, on the URL keys of the audit
 * tables. A row is one call, or an hour of verified calls that started nothing (its count).
 */
import { Fragment, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { CallCount, CallCountText } from "@/components/audit-logs/CallCount";
import { Badge } from "@/components/ui/badge";
import { CopyIconButton } from "@/components/ui/copy-icon-button";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { filterPillClass } from "@/components/ui/filter-pill";
import { InfoTip } from "@/components/ui/info-tip";
import { TimeRangeGroup } from "@/components/ui/time-range-pill";
import { useToolbarCompact } from "@/components/ui/toolbar-compact-context";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useWebhookCalls } from "@/hooks/api/useMiscApi";
import { useDebounce } from "@/hooks/useDebounce";
import { useFormatter } from "@/i18n";
import {
  AUDIT_LOG_DEFAULT_PAGE_SIZE,
  AUDIT_LOG_DEFAULT_SORT,
  clearAuditLogFilters,
  readAuditLogParams,
  WEBHOOK_CALL_KEYS,
  writeAuditLogTable,
} from "@/lib/audit-log-table-state";
import { type DataTableState, storedPageSize } from "@/lib/data-table-state";
import { hasDateRange, writeDateRange } from "@/lib/date-range";
import { exactCount } from "@/lib/number-format";
import { formatBytes } from "@/lib/utils";
import {
  WEBHOOK_OUTCOME_LABELS,
  WEBHOOK_PROOF_LABELS,
  WEBHOOK_REACHED_COLUMNS,
  WEBHOOK_REACHED_LABELS,
  WEBHOOK_REASON_LABELS,
  WEBHOOK_VERDICT_LABELS,
  WEBHOOK_VERDICT_VARIANTS,
  type WebhookCall,
  type WebhookCallRun,
  type WebhookCallsResponse,
  type WebhookReachedKind,
  type WebhookReachedObject,
  webhookCallDates,
  webhookCallTarget,
  webhookLabel,
  webhookObjectHref,
  webhookObjectLabel,
  webhookRunHref,
  webhookSenderLabel,
  webhookTargetLabel,
} from "@/lib/webhook-calls";

const STORAGE_KEY = "admin-webhook-calls";
/** Column widths under `layout="fixed"`: the target takes what is left, never less than its own floor. */
const WIDTHS = {
  time: 144,
  address: 136,
  verdict: 168,
  outcome: 144,
  provider: 120,
  integration: 152,
  account: 160,
  agent: 144,
  assignment: 160,
  event: 160,
  url: 280,
  count: 96,
  user_agent: 200,
} as const;
/** What the default columns leave the target where they are tightest, so they alone never scroll the table. */
const TARGET_MIN_WIDTH = 120;

type ReachedColumn = keyof typeof WEBHOOK_REACHED_COLUMNS;
const REACHED_KIND_ORDER = Object.keys(WEBHOOK_REACHED_LABELS);

/** The objects of *kinds* a call reached, in the order the page names them; `null` when it was not recorded. */
function reachedOf(call: WebhookCall, kinds: readonly WebhookReachedKind[]): WebhookReachedObject[] | null {
  if (!call.reached) return null;
  return call.reached.objects
    .filter((object) => kinds.includes(object.kind))
    .sort((a, b) => REACHED_KIND_ORDER.indexOf(a.kind) - REACHED_KIND_ORDER.indexOf(b.kind));
}

/** The cell of what a call reached: the first name, and how many more with their names on hover. */
function ReachedCell({ objects }: { objects: WebhookReachedObject[] | null }) {
  const { t_i18n } = useFormatter();
  if (!objects) return <TruncatedText text={t_i18n("Not recorded")} className="text-default-secondary" />;
  if (objects.length === 0) return <span className="text-default-secondary">-</span>;
  const [first, ...others] = objects.map((object) => webhookObjectLabel(object, t_i18n));
  return (
    <span className="flex min-w-0 items-center gap-1">
      <TruncatedText text={first} />
      {others.length > 0 && (
        <Tip content={others.join(", ")}>
          <span className="shrink-0 text-default-secondary">+{others.length}</span>
        </Tip>
      )}
    </span>
  );
}

/** The name of an object a call reached, a link when an administrator has a page to open it on. */
function ReachedName({ object }: { object: WebhookReachedObject }) {
  const { t_i18n } = useFormatter();
  const href = webhookObjectHref(object);
  const label = webhookObjectLabel(object, t_i18n);
  if (!href) return <span data-testid="webhook-call-object">{label}</span>;
  return (
    <Link to={href} className="text-accent hover:underline" data-testid="webhook-call-object">
      {label}
    </Link>
  );
}

const REACHED_COLUMNS = Object.keys(WEBHOOK_REACHED_COLUMNS) as ReachedColumn[];
/** @i18n-keys */
const REACHED_COLUMN_LABELS = {
  integration: "Integration",
  account: "Agent account",
  agent: "Agent",
  assignment: "Assignment or flow",
} as const satisfies Record<ReachedColumn, string>;
const REACHED_BESIDE_INTEGRATION = (REACHED_KIND_ORDER as WebhookReachedKind[]).filter((kind) => kind !== "integration");

/** What the figures leave out, on the toolbar: nothing when they hold everything. */
export function WebhookCallGaps({ data, crowded = false }: { data: WebhookCallsResponse | undefined; crowded?: boolean }) {
  const { t_i18n, locale } = useFormatter();
  // Beside the pill of a link, a compact toolbar keeps the number and its help: the words would take a second row.
  const short = useToolbarCompact() && crowded;
  const missing = (data?.left_out ?? 0) + (data?.not_recorded ?? 0) + (data?.not_attributed ?? 0);
  if (!data || missing === 0) return null;
  return (
    <span className="flex shrink-0 items-center gap-1 whitespace-nowrap content-compact" data-testid="webhook-calls-gaps">
      <CallCount value={missing} />
      <span className={short ? "sr-only" : undefined}>{t_i18n("not listed")}</span>
      <InfoTip
        label={t_i18n("Why some calls are not listed")}
        content={
          <span className="space-y-1">
            {data.left_out > 0 && (
              <span className="block">
                {t_i18n("Counted without a row of their own (at most {max} rows of each kind per hour): {count}.", {
                  max: exactCount(locale, data.max_rows_per_hour),
                  count: exactCount(locale, data.left_out),
                })}
              </span>
            )}
            {data.not_attributed > 0 && (
              <span className="block">
                {t_i18n("Not matched with the filters, too many distinct senders in one hour: {count}.", {
                  count: exactCount(locale, data.not_attributed),
                })}
              </span>
            )}
            {data.not_recorded > 0 && (
              <span className="block">{t_i18n("Not recorded: {count}.", { count: exactCount(locale, data.not_recorded) })}</span>
            )}
          </span>
        }
      />
    </span>
  );
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="content-compact text-default-secondary">{label}</dt>
      <dd className="content-base break-words">{children}</dd>
    </div>
  );
}

/** What a call reached besides its integration, each with what became of the call there and the runs it started. */
function ReachedList({ call }: { call: WebhookCall }) {
  const { t_i18n, locale } = useFormatter();
  const objects = reachedOf(call, REACHED_BESIDE_INTEGRATION);
  if (!objects) return <>{t_i18n("Not recorded")}</>;
  if (objects.length === 0) return <>{t_i18n("No agent, assignment or flow")}</>;
  return (
    <ul className="space-y-2">
      {objects.map((object) => (
        <li key={`${object.kind}:${object.id}`} data-testid="webhook-call-reached">
          <span className="text-default-secondary">{webhookLabel(WEBHOOK_REACHED_LABELS, object.kind, t_i18n)}</span>{" "}
          <ReachedName object={object} />
          <span className="block content-compact text-default-secondary">
            {/* The reason of a run that did not start already says that none did. */}
            {object.outcome === "not_started" && object.reason_code
              ? webhookLabel(WEBHOOK_REASON_LABELS, object.reason_code, t_i18n)
              : webhookLabel(WEBHOOK_OUTCOME_LABELS, object.outcome, t_i18n)}
            {!call.id && (
              <>
                {" ("}
                <CallCountText
                  value={object.calls}
                  write={(shown) => t_i18n("{count, plural, one {{shown} call} other {{shown} calls}}", { count: object.calls, shown })}
                />
                {")"}
              </>
            )}
            {runsOf(call, object).map((run) => (
              <Fragment key={run.id}>
                {" · "}
                <Link to={webhookRunHref(run)} className="text-accent hover:underline" data-testid="webhook-call-run">
                  {t_i18n("Open the run")}
                </Link>
              </Fragment>
            ))}
          </span>
        </li>
      ))}
      {call.reached?.cut && (
        <li className="content-compact text-default-secondary">
          {t_i18n("More were reached: {count} are kept for each call.", { count: exactCount(locale, call.reached.objects.length) })}
        </li>
      )}
    </ul>
  );
}

/** The runs *object* started that still exist; those of an agent are shown on its assignments. */
function runsOf(call: WebhookCall, object: WebhookReachedObject): WebhookCallRun[] {
  if (object.kind !== "assignment" && object.kind !== "flow") return [];
  return call.run_links.filter((run) => object.runs.includes(run.id));
}

/** One call in full: who sent it, to which URL, why it was accepted or refused, and what it reached. */
function WebhookCallDialog({ call, onClose }: { call: WebhookCall | null; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const deleted = call ? call.runs.length - call.run_links.length : 0;
  const integrations = call && reachedOf(call, WEBHOOK_REACHED_COLUMNS.integration);
  // Shown on the object that started them; the others here: a call recorded before, or one whose list is cut.
  const told = new Set(call?.reached?.objects.flatMap((object) => runsOf(call, object).map((run) => run.id)));
  const otherRuns = call?.run_links.filter((run) => !told.has(run.id)) ?? [];
  return (
    <Dialog open={!!call} onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        className="max-w-2xl max-h-[80vh] overflow-y-auto"
        // Focus the dialog itself: its first control is a date or a link, whose tooltip would open with it.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement).focus();
        }}
      >
        <DialogHeader>
          <DialogTitle className="text-base">{t_i18n("Webhook call")}</DialogTitle>
          <DialogDescription>
            {call?.id
              ? t_i18n("What was received. The content of the call is not kept here.")
              : call?.others
                ? t_i18n("Too many different senders called in this hour: these calls are counted together.")
                : t_i18n("Calls that started nothing are counted by the hour.")}
          </DialogDescription>
        </DialogHeader>
        {call && (
          <dl className="grid grid-cols-2 gap-4" data-testid="webhook-call-detail">
            <Fact label={t_i18n("Date")}>
              <DateTimeCell value={call.at} />
            </Fact>
            <Fact label={t_i18n("Sender address")}>{webhookSenderLabel(call, t_i18n)}</Fact>
            <Fact label={t_i18n("Verdict")}>
              {webhookLabel(WEBHOOK_VERDICT_LABELS, call.verdict, t_i18n)}
              {call.proofs.length > 0 && ` (${call.proofs.map((proof) => webhookLabel(WEBHOOK_PROOF_LABELS, proof, t_i18n)).join(", ")})`}
            </Fact>
            <Fact label={t_i18n("Outcome")}>{webhookLabel(WEBHOOK_OUTCOME_LABELS, call.outcome, t_i18n)}</Fact>
            <Fact label={t_i18n("Sent to")}>{webhookCallTarget(call, t_i18n)}</Fact>
            {!call.others && call.id && (
              <div className="col-span-2">
                <Fact label={t_i18n("Webhook URL")}>
                  {call.url ? (
                    <span className="flex items-start gap-2">
                      <span className="min-w-0 break-all" data-testid="webhook-call-url">{`${call.method} ${call.url}`}</span>
                      <CopyIconButton value={call.url} label={t_i18n("Copy the webhook URL")} className="shrink-0" />
                    </span>
                  ) : (
                    t_i18n("Not recorded")
                  )}
                </Fact>
              </div>
            )}
            {call.provider_name && <Fact label={t_i18n("Provider")}>{call.provider_name}</Fact>}
            {!call.others && (
              <Fact label={t_i18n("Integration")}>
                {!integrations ? (
                  t_i18n("Not recorded")
                ) : integrations.length === 0 ? (
                  t_i18n("None")
                ) : (
                  <ul className="space-y-1">
                    {integrations.map((object) => (
                      <li key={object.id}>
                        <ReachedName object={object} />
                      </li>
                    ))}
                  </ul>
                )}
              </Fact>
            )}
            {call.event && <Fact label={t_i18n("Event")}>{call.event}</Fact>}
            {call.id ? (
              call.size !== null && <Fact label={t_i18n("Size")}>{formatBytes(call.size)}</Fact>
            ) : (
              <Fact label={t_i18n("Calls")}>
                <CallCountText value={call.count} />
              </Fact>
            )}
            {call.reason_code && (
              <div className="col-span-2">
                <Fact label={t_i18n("Reason")}>
                  {webhookLabel(WEBHOOK_REASON_LABELS, call.reason_code, t_i18n)}
                  {call.reason && <span className="mt-1 block content-compact text-default-secondary">{call.reason}</span>}
                </Fact>
              </div>
            )}
            {!call.others && (
              <div className="col-span-2">
                <Fact label={t_i18n("Reached")}>
                  <ReachedList call={call} />
                </Fact>
              </div>
            )}
            {(otherRuns.length > 0 || deleted > 0) && (
              <div className="col-span-2">
                <Fact label={t_i18n("Runs started")}>
                  <ul className="space-y-1">
                    {otherRuns.map((run) => (
                      <li key={run.id}>
                        <Link to={webhookRunHref(run)} className="text-accent hover:underline" data-testid="webhook-call-run">
                          {run.name ?? t_i18n("Run")}
                        </Link>
                      </li>
                    ))}
                    {deleted > 0 && (
                      <li className="text-default-secondary">
                        {t_i18n("{count, plural, one {# run no longer exists} other {# runs no longer exist}}", { count: deleted })}
                      </li>
                    )}
                  </ul>
                </Fact>
              </div>
            )}
            {call.user_agent && (
              <div className="col-span-2">
                <Fact label={t_i18n("User agent")}>{call.user_agent}</Fact>
              </div>
            )}
          </dl>
        )}
      </DialogContent>
    </Dialog>
  );
}

export function WebhookCallList() {
  const { t_i18n, locale } = useFormatter();
  const [searchParams, setSearchParams] = useSearchParams();
  const [selected, setSelected] = useState<WebhookCall | null>(null);

  const fallbackSize = storedPageSize(STORAGE_KEY, AUDIT_LOG_DEFAULT_PAGE_SIZE);
  const { table, range } = useMemo(
    () => readAuditLogParams(searchParams, "", fallbackSize, WEBHOOK_CALL_KEYS),
    [searchParams, fallbackSize],
  );
  const search = useDebounce(table.search, 300);
  // Resolved once per URL, so paging reads the same period.
  const dates = useMemo(() => webhookCallDates(range), [range]);
  const every = useMemo(() => webhookCallDates({ preset: "", from: "", to: "" }), []);
  const picked = (key: string) => (table.filters[key] ?? []).join(",") || undefined;
  const run = table.filters.run?.[0];

  const { data, isLoading, isError, refetch } = useWebhookCalls({
    ...dates,
    search: search || undefined,
    verdict: picked("verdict"),
    outcome: picked("outcome"),
    provider: picked("provider"),
    target: picked("target"),
    address: picked("address"),
    reached: REACHED_COLUMNS.flatMap((column) => table.filters[column] ?? []).join(",") || undefined,
    run_id: run,
    sort: table.sort?.key,
    direction: table.sort?.direction,
    limit: table.pageSize,
    offset: table.page * table.pageSize,
    senders: 0,
  });
  // Every call kept: the choices of the pills, and the N of "n of N".
  const { data: everything } = useWebhookCalls({ ...every, limit: 1, senders: 0 });

  const write = (next: URLSearchParams) => setSearchParams(next, { replace: true });
  const onTableState = (next: DataTableState) =>
    write(writeAuditLogTable(searchParams, "", table, next, AUDIT_LOG_DEFAULT_PAGE_SIZE, WEBHOOK_CALL_KEYS));
  const without = (key: string) => {
    const { [key]: _removed, ...filters } = table.filters;
    onTableState({ ...table, filters });
  };

  const labelled = (labels: Readonly<Record<string, string>>) =>
    Object.entries(labels).map(([value, label]) => ({ value, label: t_i18n(label) }));
  const filters: DataTableFilter<WebhookCall>[] = [
    { key: "verdict", label: "Verdict", options: labelled(WEBHOOK_VERDICT_LABELS) },
    { key: "outcome", label: "Outcome", options: labelled(WEBHOOK_OUTCOME_LABELS) },
    {
      key: "provider",
      label: "Provider",
      options: (everything?.providers ?? []).map(({ provider, name }) => ({ value: provider, label: name })),
    },
    ...REACHED_COLUMNS.map((column) => ({
      key: column,
      label: REACHED_COLUMN_LABELS[column],
      options: (everything?.reached ?? [])
        .filter(({ kind }) => (WEBHOOK_REACHED_COLUMNS[column] as readonly WebhookReachedKind[]).includes(kind))
        .map((object) => ({ value: `${object.kind}:${object.id}`, label: webhookObjectLabel(object, t_i18n) })),
    })),
    {
      key: "target",
      label: "Sent to",
      options: (everything?.targets ?? []).map(({ target, name }) => ({
        value: target,
        label: webhookTargetLabel(
          target,
          name,
          everything?.providers.find(({ provider }) => provider === target.split(":")[1])?.name ?? "",
          t_i18n,
        ),
      })),
    },
  ];

  const reachedColumn = (
    column: ReachedColumn,
    hideBelow: DataTableColumn<WebhookCall>["hideBelow"],
  ): DataTableColumn<WebhookCall> => ({
    key: column,
    header: REACHED_COLUMN_LABELS[column],
    width: WIDTHS[column],
    hideable: true,
    hideBelow,
    cell: (call) => <ReachedCell objects={reachedOf(call, WEBHOOK_REACHED_COLUMNS[column])} />,
  });

  const columns: DataTableColumn<WebhookCall>[] = [
    {
      key: "time",
      header: "Date",
      width: WIDTHS.time,
      firstSort: "desc",
      sortValue: (call) => call.at,
      cell: (call) => <DateTimeCell value={call.at} />,
    },
    {
      key: "target",
      header: "Sent to",
      minWidth: TARGET_MIN_WIDTH,
      cell: (call) => <TruncatedText text={webhookCallTarget(call, t_i18n)} />,
    },
    {
      key: "address",
      header: "Sender",
      width: WIDTHS.address,
      hideable: true,
      // In the dialog and on the senders tab: what the call reached takes its place first.
      hideBelow: "9xl",
      sortValue: (call) => call.address,
      cell: (call) => <TruncatedText text={webhookSenderLabel(call, t_i18n)} />,
    },
    {
      key: "verdict",
      header: "Verdict",
      width: WIDTHS.verdict,
      hideable: true,
      sortValue: (call) => call.verdict,
      cell: (call) => (
        <Badge variant={WEBHOOK_VERDICT_VARIANTS[call.verdict] ?? "secondary"} className="content-caption min-w-0 max-w-full">
          <TruncatedText text={webhookLabel(WEBHOOK_VERDICT_LABELS, call.verdict, t_i18n)} />
        </Badge>
      ),
    },
    {
      key: "outcome",
      header: "Outcome",
      width: WIDTHS.outcome,
      hideable: true,
      sortValue: (call) => call.outcome,
      cell: (call) => <TruncatedText text={webhookLabel(WEBHOOK_OUTCOME_LABELS, call.outcome, t_i18n)} />,
    },
    {
      key: "provider",
      header: "Provider",
      width: WIDTHS.provider,
      hideable: true,
      // The target keeps a readable width at every window.
      hideBelow: "8xl",
      sortValue: (call) => call.provider,
      cell: (call) => <TruncatedText text={call.provider_name || "-"} />,
    },
    reachedColumn("integration", "6xl"),
    reachedColumn("account", "8xl"),
    reachedColumn("agent", "6xl"),
    reachedColumn("assignment", "3xl"),
    {
      key: "url",
      header: "Webhook URL",
      width: WIDTHS.url,
      hideable: true,
      defaultHidden: true,
      cell: (call) => <TruncatedText text={call.url || "-"} />,
    },
    {
      key: "event",
      header: "Event",
      width: WIDTHS.event,
      hideable: true,
      defaultHidden: true,
      cell: (call) => <TruncatedText text={call.event || "-"} />,
    },
    {
      key: "count",
      header: "Calls",
      width: WIDTHS.count,
      hideable: true,
      align: "right",
      cell: (call) => <CallCount value={call.count} />,
    },
    {
      key: "user_agent",
      header: "User agent",
      width: WIDTHS.user_agent,
      hideable: true,
      defaultHidden: true,
      cell: (call) => <TruncatedText text={call.user_agent || "-"} />,
    },
  ];

  const linked = [
    ...(table.filters.address ?? []).slice(0, 1).map((address) => ({ key: "address", label: t_i18n("Sender: {address}", { address }) })),
    ...(run ? [{ key: "run", label: t_i18n("The call that started a run") }] : []),
  ];
  // The run names a call that is not there: nothing else narrows the list, so it left the platform.
  const onlyRun = !!run && !search && !hasDateRange(range) && Object.entries(table.filters).every(([key, values]) => key === "run" || values.length === 0);

  return (
    <>
      <DataTable
        rows={data?.calls ?? []}
        columns={columns}
        rowKey={(call) => call.id ?? [call.at, call.provider, call.target, call.address, call.others, call.verdict, call.outcome].join("|")}
        server={{ total: data?.total ?? 0 }}
        totalAll={everything?.total}
        state={table}
        onStateChange={onTableState}
        storageKey={STORAGE_KEY}
        defaultPageSize={25}
        defaultSort={AUDIT_LOG_DEFAULT_SORT}
        searchPlaceholder={t_i18n("Search a sender address...")}
        compactSearch
        filters={filters}
        filtersInPill
        filterPills={<TimeRangeGroup value={range} onChange={(next) => write(writeDateRange(searchParams, "", next))} testId="audit-logs-time-range" />}
        toolbarLead={
          linked.length > 0 ? (
            <span className="flex items-center gap-2">
              {linked.map(({ key, label }) => (
                // A press takes the filter away, as on a chosen tag of TagFilter.
                <button
                  key={key}
                  type="button"
                  aria-label={t_i18n("Remove filter: {filter}", { filter: label })}
                  className={filterPillClass(true, "max-w-52")}
                  data-testid="webhook-calls-scope"
                  onClick={() => without(key)}
                >
                  <TruncatedText text={label} />
                  <Icon name="x" size={16} className="shrink-0" aria-hidden />
                </button>
              ))}
            </span>
          ) : undefined
        }
        toolbar={<WebhookCallGaps data={data} crowded={linked.length > 0} />}
        // `address` and `run` are filters of the table's own state: it counts them itself.
        externalFilterCount={hasDateRange(range) ? 1 : 0}
        onClearAll={() => write(clearAuditLogFilters(searchParams, "", WEBHOOK_CALL_KEYS))}
        isLoading={isLoading}
        isError={isError}
        onRetry={() => void refetch()}
        emptyLabel={t_i18n("No webhook call received yet.")}
        noResultsLabel={
          onlyRun && data
            ? t_i18n(
                "The call that started this run is not listed. Calls are deleted after {count, plural, one {# day} other {# days}}, and past {max} calls of one kind in an hour the others are only counted.",
                { count: data.retention_days, max: exactCount(locale, data.max_rows_per_hour) },
              )
            : t_i18n("No webhook call matches your filters.")
        }
        onRowClick={setSelected}
        rowTestId="webhook-call-row"
        layout="fixed"
      />
      <WebhookCallDialog call={selected} onClose={() => setSelected(null)} />
    </>
  );
}
