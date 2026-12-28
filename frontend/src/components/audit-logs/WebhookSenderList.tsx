// SPDX-License-Identifier: Apache-2.0

/**
 * The inbound webhook calls per sender address (`/logs/webhook-senders`, administrators): how
 * many of each verdict an address sent. A row opens its calls. Client mode: the addresses of
 * the period come whole, up to a thousand, the most active first.
 */
import { useMemo } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { CallCount } from "@/components/audit-logs/CallCount";
import { WebhookCallGaps } from "@/components/audit-logs/WebhookCallList";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { TimeRangeGroup } from "@/components/ui/time-range-pill";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useWebhookCalls } from "@/hooks/api/useMiscApi";
import { useFormatter } from "@/i18n";
import { WEBHOOK_CALL_KEYS, readAuditLogParams } from "@/lib/audit-log-table-state";
import { hasDateRange, writeDateRange } from "@/lib/date-range";
import { WEBHOOK_CALLS_PATH, WEBHOOK_VERDICT_LABELS, type WebhookSender, webhookCallDates, webhookSenderLabel } from "@/lib/webhook-calls";

/** The most addresses the API lists. */
const MAX_SENDERS = 1000;
const FIGURE_WIDTH = 132;
/** The verdicts as column heads, short enough for their column. @i18n-keys */
const VERDICT_HEADS = { verified: "Verified", unverified: "Not verified", refused: "Refused", url_check: "URL check" } as const;
const VERDICTS = ["verified", "unverified", "refused", "url_check"] as const;

export function WebhookSenderList() {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { range } = useMemo(() => readAuditLogParams(searchParams, "", 25, WEBHOOK_CALL_KEYS), [searchParams]);
  const dates = useMemo(() => webhookCallDates(range), [range]);
  const { data, isLoading, isError, refetch } = useWebhookCalls({ ...dates, limit: 1, senders: MAX_SENDERS });

  const nameOf = (sender: WebhookSender) => webhookSenderLabel(sender, t_i18n);

  const columns: DataTableColumn<WebhookSender>[] = [
    {
      key: "address",
      header: "Sender address",
      sortValue: nameOf,
      csv: nameOf,
      cell: (sender) => <TruncatedText text={nameOf(sender)} />,
    },
    ...VERDICTS.map(
      (verdict): DataTableColumn<WebhookSender> => ({
        key: verdict,
        header: VERDICT_HEADS[verdict],
        width: FIGURE_WIDTH,
        align: "right",
        hideable: true,
        firstSort: "desc",
        sortValue: (sender) => sender[verdict],
        csv: (sender) => sender[verdict],
        cell: (sender) => <CallCount value={sender[verdict]} />,
      }),
    ),
    {
      key: "total",
      header: "Calls",
      width: FIGURE_WIDTH,
      align: "right",
      hideable: true,
      firstSort: "desc",
      sortValue: (sender) => sender.total,
      csv: (sender) => sender.total,
      cell: (sender) => <CallCount value={sender.total} />,
    },
  ];
  const filters: DataTableFilter<WebhookSender>[] = [
    {
      key: "verdict",
      label: "Verdict",
      values: (sender) => VERDICTS.filter((verdict) => sender[verdict] > 0),
      options: VERDICTS.map((verdict) => ({ value: verdict, label: t_i18n(WEBHOOK_VERDICT_LABELS[verdict]) })),
    },
  ];
  const onRange = (next: typeof range) => setSearchParams((prev) => writeDateRange(prev, "", next), { replace: true });

  /** Every filter of the page in one write; the sort and the page size stay. */
  const clearAll = () =>
    setSearchParams((prev) => new URLSearchParams([...prev].filter(([key]) => /(sort|dir|size)$/.test(key))), { replace: true });

  const open = (sender: WebhookSender) => {
    const params = writeDateRange(new URLSearchParams(), "", range);
    params.set("address", sender.address ?? "");
    navigate(`${WEBHOOK_CALLS_PATH}?${params}`);
  };

  return (
    <DataTable
      rows={data?.senders ?? []}
      columns={columns}
      rowKey={(sender) => sender.address ?? (sender.others ? "others" : "unknown")}
      searchFields={(sender) => [nameOf(sender)]}
      searchPlaceholder={t_i18n("Search a sender address...")}
      compactSearch
      filtersInPill
      // The plain panel, as on Webhook calls: it fits the time range, wider than one column of the faceted panel.
      facetGrid={false}
      filters={filters}
      filterPills={<TimeRangeGroup value={range} onChange={onRange} testId="audit-logs-time-range" />}
      externalFilterCount={hasDateRange(range) ? 1 : 0}
      onClearAll={clearAll}
      totalAll={data?.senders_total}
      defaultSort={{ key: "total", direction: "desc" }}
      defaultPageSize={25}
      urlKey="ws"
      storageKey="admin-webhook-senders"
      exportName="webhook-senders"
      toolbar={<WebhookCallGaps data={data} />}
      isLoading={isLoading}
      isError={isError}
      onRetry={() => void refetch()}
      emptyLabel={t_i18n("No webhook call received yet.")}
      noResultsLabel={t_i18n("No sender matches your filters.")}
      onRowClick={open}
      rowOpens={(sender) => sender.address !== null}
      rowTestId="webhook-sender-row"
      layout="fixed"
    />
  );
}
