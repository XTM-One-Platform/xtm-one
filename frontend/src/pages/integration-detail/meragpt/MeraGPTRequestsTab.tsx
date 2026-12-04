import { useState, type FormEvent, type ReactNode } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useMeraGPTRequest } from "@/hooks/api/useMeraGPTApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import type { Integration, MeraGPTRequest, MeraGPTRequestBlock } from "@/types";
import { formatTokens } from "../openrouter/openrouter-console";
import { formatRequestCost, requestIdFrom } from "./meragpt-console";
import { ConsoleErrorNote } from "./MeraGPTModelsTab";

/** One figure of a request: its label, its value, and what it counts. */
function Figure({ label, value, hint }: { label: string; value: ReactNode; hint: string }) {
  return (
    <div className="rounded-sm border border-elevation-subtle-soft px-4 py-3">
      <dt className="content-caption font-medium uppercase tracking-wider text-default-secondary">{label}</dt>
      <dd className="mt-1 content-base font-medium tabular-nums">{value}</dd>
      <dd className="content-caption text-default-secondary">{hint}</dd>
    </div>
  );
}

/** One request's figures and, for a rewrite, its blocks. */
function RequestDetail({ request }: { request: MeraGPTRequest }) {
  const { t_i18n, intl } = useFormatter();
  const numbers = useNumberFormat();
  const tokens = `${formatTokens(request.input_tokens, intl.locale)} / ${formatTokens(request.output_tokens, intl.locale)}`;
  const blockColumns: DataTableColumn<MeraGPTRequestBlock>[] = [
    { key: "index", header: "Block", width: 90, align: "right", cell: (b) => (b.index === null ? "—" : b.index + 1), sortValue: (b) => b.index ?? -1, firstSort: "asc", csv: (b) => b.index ?? "" },
    { key: "words", header: "Words", width: 100, align: "right", cell: (b) => b.words ?? "—", sortValue: (b) => b.words ?? -1, csv: (b) => b.words ?? "" },
    {
      key: "status",
      header: "Status",
      width: 140,
      cell: (b) => (b.status ? <Badge variant={b.status === "rewritten" ? "success" : "outline"}>{b.status}</Badge> : "—"),
      sortValue: (b) => b.status ?? "",
      csv: (b) => b.status ?? "",
    },
    { key: "reason", header: "Reason", width: 320, hideable: true, cell: (b) => <span className="block truncate text-default-secondary">{b.reason ?? "—"}</span>, csv: (b) => b.reason ?? "" },
  ];
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2 content-base">
        <span className="font-mono-plex">{request.id}</span>
        {request.model && <Badge variant="outline">{request.model}</Badge>}
        {request.status && <Badge variant={request.status === "succeeded" ? "success" : "warning"}>{request.status}</Badge>}
      </div>
      <dl className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Figure label={t_i18n("Cost")} value={formatRequestCost(request.cost_usd)} hint={t_i18n("Failed requests are not charged.")} />
        <Figure label={t_i18n("Tokens in / out")} value={tokens} hint={t_i18n("Input and output tokens")} />
        <Figure
          label={t_i18n("Latency")}
          value={request.latency_ms === null ? "—" : t_i18n("{ms} ms", { ms: numbers.count(Math.round(request.latency_ms)) })}
          hint={t_i18n("Time MeraGPT took to answer")}
        />
        <Figure
          label={t_i18n("Blocks rewritten")}
          value={request.rewritten === null || request.total === null ? "—" : `${request.rewritten} / ${request.total}`}
          hint={t_i18n("Paragraphs Restyler rewrote")}
        />
      </dl>
      {request.blocks.length > 0 && (
        <DataTable
          rows={request.blocks}
          columns={blockColumns}
          layout="fixed"
          rowKey={(b) => String(b.index)}
          defaultSort={{ key: "index", direction: "asc" }}
          searchFields={(b) => [b.status ?? "", b.reason ?? ""]}
          searchPlaceholder={t_i18n("Search blocks...")}
          noFilters="One request's blocks, in document order: the sortable columns find one."
          exportName={`meragpt-request-${request.id}`}
          urlKey="mgb_"
          storageKey="meragpt-request-blocks"
          emptyLabel={t_i18n("No block in this request")}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// MeraGPT requests - sub-page under /integrations/:id/requests: what one
// request cost and how it went, read by its id. MeraGPT keeps the metadata of
// every request (never its text) and serves no usage listing, so a request is
// looked up one at a time.
// ---------------------------------------------------------------------------
export function MeraGPTRequestsTab({ integration }: { integration: Integration }) {
  const { t_i18n } = useFormatter();
  const aiOff = useAiActionDisabled();
  const [text, setText] = useState("");
  const [requestId, setRequestId] = useState<string | null>(null);
  const request = useMeraGPTRequest(integration.id, aiOff ? null : requestId);
  if (aiOff) return <AiDisabledNotice />;
  const typedId = requestIdFrom(text);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (typedId) setRequestId(typedId);
  };
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base">{t_i18n("Look up a request")}</CardTitle>
        <CardDescription>
          {t_i18n("What one MeraGPT request cost and how it went: its model, status, latency, tokens and, for a rewrite, its blocks. MeraGPT keeps no text and lists no usage, so a request is read by its id.")}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <form onSubmit={submit} className="space-y-1.5">
          <Label htmlFor="meragpt-request-id">{t_i18n("Request ID")}</Label>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              id="meragpt-request-id"
              aria-label={t_i18n("Request ID")}
              aria-describedby="meragpt-request-id-help"
              className="w-96 max-w-full font-mono-plex"
              value={text}
              maxLength={200}
              onChange={(e) => setText(e.target.value)}
            />
            <Button type="submit" size="sm" disabled={!typedId || request.isFetching}>
              {t_i18n("Look up")}
            </Button>
          </div>
          <p id="meragpt-request-id-help" className="content-caption text-default-secondary">
            {t_i18n("The id of a MeraGPT answer: its id field, or its X-Request-Id header.")}
          </p>
        </form>
        {request.error ? (
          <ConsoleErrorNote error={request.error as Error} />
        ) : request.data ? (
          <RequestDetail request={request.data} />
        ) : request.isFetching ? (
          <p className="content-compact text-default-secondary">{t_i18n("Loading...")}</p>
        ) : null}
      </CardContent>
    </Card>
  );
}
