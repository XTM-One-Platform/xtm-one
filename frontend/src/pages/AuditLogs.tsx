// SPDX-License-Identifier: Apache-2.0

import { AuditLogList } from "@/components/audit-logs/AuditLogList";
import { WebhookCallList } from "@/components/audit-logs/WebhookCallList";
import { WebhookSenderList } from "@/components/audit-logs/WebhookSenderList";
import { DetailTabs, type DetailTab } from "@/components/ui/detail-tabs";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { useWebhookCalls } from "@/hooks/api/useMiscApi";
import { useObservabilityConfig } from "@/hooks/api/useSettingsApi";
import { useTabParam } from "@/hooks/useTabParam";
import { useFormatter } from "@/i18n";

type Tab = "actions" | "webhook-calls" | "webhook-senders";

const TABS: DetailTab<Tab>[] = [
  { key: "actions", label: "User actions", glyph: "file-text" },
  { key: "webhook-calls", label: "Webhook calls", glyph: "network" },
  { key: "webhook-senders", label: "Webhook senders", glyph: "server" },
];

/** The retention of the webhook calls, said in the title's help while one of their tabs is open. */
function WebhookCallsHelp() {
  const { t_i18n } = useFormatter();
  const { data } = useWebhookCalls({ limit: 1, senders: 0 });
  return (
    <span className="space-y-1">
      <span className="block">
        {t_i18n("Every call received on a webhook URL of the platform: its sender address, whether the sender was verified, and what it started. The content of a call is not kept here.")}
      </span>
      {data ? " " : null}
      {data ? (
        <span className="block">
          {t_i18n("Calls older than {count, plural, one {# day} other {# days}} are deleted automatically. A sender address is personal data.", {
            count: data.retention_days,
          })}
        </span>
      ) : null}
    </span>
  );
}

/**
 * The platform audit trail (admin). The list is the shared audit log table on the
 * DataTable (#9378 slice 6y): search, Action, Entity, User and Time range pills,
 * server sort, the total and one pager, the state in the URL keys the page always had.
 * Beside it, the inbound webhook calls, one by one and per sender address.
 */
export default function AuditLogs() {
  const { t_i18n } = useFormatter();
  const { data: observability } = useObservabilityConfig();
  const [rawTab] = useTabParam<Tab>("actions");
  const tab = TABS.some(({ key }) => key === rawTab) ? rawTab : "actions";

  return (
    <div className="space-y-6">
      {/* One header row (#10215): the page's help and its retention rule are the title's "i". */}
      <ListPageHeader
        title={t_i18n("Audit logs")}
        infoLabel={t_i18n("About audit logs")}
        info={
          tab === "actions" ? (
            <span className="space-y-1">
              <span className="block">
                {t_i18n("Track all user actions across the platform: creation, updates, deletions, configuration changes, and more.")}
              </span>
              {/* A space between the two sentences, so the tip's text reads as two sentences to a screen reader (UX r1 N1). */}
              {observability ? " " : null}
              {observability ? (
                <span className="block" data-testid="audit-logs-retention-hint">
                  {t_i18n("Entries older than {count, plural, one {# day} other {# days}} are deleted automatically.", {
                    count: observability.audit_log_retention_days,
                  })}
                </span>
              ) : null}
            </span>
          ) : (
            <WebhookCallsHelp />
          )
        }
      />
      <DetailTabs tabs={TABS} active={tab} ariaLabel={t_i18n("Audit logs")} />
      {tab === "actions" && <AuditLogList prefix="" storageKey="admin-audit-logs" emptyLabel={t_i18n("No audit logs yet.")} />}
      {tab === "webhook-calls" && <WebhookCallList />}
      {tab === "webhook-senders" && <WebhookSenderList />}
    </div>
  );
}
