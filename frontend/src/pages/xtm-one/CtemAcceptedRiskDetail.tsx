// SPDX-License-Identifier: Apache-2.0

/**
 * One accepted risk, `/ctem/cases/accepted-risks/:id` (#6744): a sentence says who accepted what, where, until when and
 * what happens then; the reason and where it comes from follow, what it covers with whether each part is still
 * reported, the signals it holds now, and every change with who made it and why. The actions are drawn for a person who
 * may take them; anyone else reads who can.
 */
import type { ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Alert, Icon } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { EntityPageHeader, EntityPageHeaderSkeleton } from "@/components/ui/entity-page-header";
import { NotFoundState } from "@/components/ui/not-found-state";
import { SettingsReadField, SettingsReadGrid } from "@/components/ui/settings-read-view";
import { ListSkeleton } from "@/components/ui/skeleton";
import { TruncatedText } from "@/components/ui/truncated-text";
import { UserTime } from "@/components/ui/user-time";
import { useAcceptedRisk, type AcceptedRiskDetail, type AcceptedRiskEvent, type AcceptedRiskItem } from "@/hooks/api/useCtemAcceptedRisksApi";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { ACCEPTED_RISKS_PATH } from "@/lib/organization-profile-tabs";
import { workItemPath } from "@/lib/task-routes";
import { AcceptedRiskActions } from "./ctem/AcceptedRiskActions";
import { KnownExploitedMark, RiskEnds, RiskStatusChip, coversLine, endDayText, reportedText } from "./ctem/accepted-risk-text";
import { reopensItsCase, riskValueLabel } from "./ctem/accepted-risks-model";
import { CaseSeverityChip } from "./ctem/case-loop";
import { signalsHref } from "./ctem/loop/signals-route";

type Formatter = ReturnType<typeof useFormatter>;

const RiskGlyph = ({ className }: { className?: string }) => <Icon name="circle-check" size={16} className={className} />;

/** Who accepted what, where, until when, and what happens on that day. */
function riskSentence(risk: AcceptedRiskDetail, formatter: Pick<Formatter, "t_i18n" | "intl">): string {
  const { t_i18n } = formatter;
  const who = risk.accepted_by?.name || t_i18n("Not known");
  const where = coversLine(risk.covers, formatter);
  const date = endDayText(risk, formatter);
  const accepted = t_i18n("Accepted by: {who}. Where: {where}.", { who, where });
  if (risk.status !== "active") return `${accepted} ${t_i18n("It has ended: it holds no signal any more.")}`;
  if (!risk.expires_at) return `${accepted} ${t_i18n("It has no end date: it stays accepted until a person ends it.")}`;
  return `${accepted} ${
    reopensItsCase(risk)
      ? t_i18n("On {date} the case reopens as New and the signals held are judged again.", { date })
      : t_i18n("On {date} the signals held are judged again.", { date })
  }`;
}

/** The fields a history line names, English, translated where drawn. @i18n-keys */
const FIELD_LABEL = {
  reason: "Reason",
  expires_at: "End date",
  owner_user_id: "Owner",
  owner_group_id: "Owner",
  owner_name: "Owner",
  covers: "What it covers",
  title: "Name",
} as const satisfies Record<string, string>;
const isField = (name: string): name is keyof typeof FIELD_LABEL => name in FIELD_LABEL;
/** What a history line did, English, translated where drawn. @i18n-keys */
const EVENT_LABEL = { created: "Risk accepted", edited: "Changed", ended: "Ended", expired: "Expired" } as const satisfies Record<string, string>;
const isEvent = (change: string): change is keyof typeof EVENT_LABEL => change in EVENT_LABEL;

function eventText(event: AcceptedRiskEvent, formatter: Pick<Formatter, "t_i18n" | "intl">): string {
  const { t_i18n } = formatter;
  const label = t_i18n(EVENT_LABEL[isEvent(event.change) ? event.change : "edited"]);
  if (event.change !== "edited" || !event.after) return label;
  const fields = [
    ...new Set(
      Object.keys(event.after)
        .filter(isField)
        .filter((name) => name !== "expires_at")
        .map((name) => t_i18n(FIELD_LABEL[name])),
    ),
  ];
  if ("expires_at" in event.after) {
    const day = (value: unknown) => endDayText({ expires_at: typeof value === "string" ? value : null }, formatter);
    fields.push(t_i18n("End date from {before} to {after}", { before: day(event.before?.expires_at), after: day(event.after.expires_at) }));
  }
  return fields.length ? `${label}: ${fields.join(", ")}` : label;
}

function Section({ title, children, testId }: { title: string; children: ReactNode; testId: string }) {
  return (
    <Card data-testid={testId}>
      <CardHeader className="p-4 pb-3">
        <CardTitle className="content-base">{title}</CardTitle>
      </CardHeader>
      <CardContent className="p-4 pt-0">{children}</CardContent>
    </Card>
  );
}

function CoveredTable({ risk }: { risk: AcceptedRiskDetail }) {
  const formatter = useFormatter();
  const { t_i18n } = formatter;
  // A signal's subject may be the flaw itself, in lower case: it is written once.
  const what = (item: AcceptedRiskItem) => {
    const cves = item.cves ?? [];
    const named = (item.subjects ?? []).map(([, name]) => name).filter((name) => !cves.includes(name.toUpperCase()));
    return [...cves, ...named].join(", ") || "-";
  };
  const where = (item: AcceptedRiskItem) =>
    item.where === "everywhere" ? t_i18n("Everywhere") : item.names?.join(", ") || t_i18n("No device");
  const columns: DataTableColumn<AcceptedRiskItem & { key: string }>[] = [
    { key: "what", header: "What is accepted", cell: (item) => <TruncatedText text={what(item)} className="font-medium" />, sortValue: what, csv: what },
    { key: "where", header: "Where it applies", hideable: true, cell: (item) => <TruncatedText text={where(item)} />, sortValue: where, csv: where },
    { key: "reported", header: "Still reported", hideable: true, width: 144, cell: (item) => reportedText(item, formatter), sortValue: (item) => item.reported_open, csv: (item) => reportedText(item, formatter) },
  ];
  return (
    <DataTable
      rows={risk.items.map((item, i) => ({ ...item, key: String(i) }))}
      columns={columns}
      layout="fixed"
      rowKey={(item) => item.key}
      searchFields={(item) => [what(item), where(item)]}
      noFilters="what one accepted risk covers: searched and sorted"
      defaultPageSize={10}
      exportName="accepted-risk-covers"
      storageKey="ctem-accepted-risk-covers"
      emptyLabel={t_i18n("Nothing recorded")}
      rowTestId="ctem-accepted-risk-item"
    />
  );
}

/** What the history of the case could not establish when the risk was recorded, for a person to confirm. */
function ToConfirm({ risk }: { risk: AcceptedRiskDetail }) {
  const { t_i18n } = useFormatter();
  if (risk.status !== "active" || risk.to_confirm.length === 0) return null;
  const names = [...new Set(risk.to_confirm.flatMap((doubt) => doubt.names ?? []))];
  const notAccepted = risk.to_confirm.some((doubt) => doubt.code === "not_accepted");
  return (
    <Alert
      severity="warning"
      data-testid="ctem-accepted-risk-to-confirm"
      title={t_i18n("To be confirmed by a person")}
      description={[
        notAccepted
          ? t_i18n("The answer recorded on the decision does not accept this risk. Confirm it by changing what it covers, or end it.")
          : t_i18n("The history of the case does not say all that was accepted. Check what it covers below and correct it."),
        ...(names.length ? [t_i18n("Left out: {names}.", { names: names.join(", ") })] : []),
      ].join(" ")}
    />
  );
}

export default function CtemAcceptedRiskDetail() {
  const { id } = useParams<{ id: string }>();
  const formatter = useFormatter();
  const { t_i18n, intl } = formatter;
  const navigate = useNavigate();
  const now = useNow();
  const { data: risk, isError, error, refetch } = useAcceptedRisk(id);

  if (isError && !risk) {
    const gone = [404, 422].includes((error as Error & { status?: number }).status ?? 0);
    return (
      <NotFoundState
        icon={RiskGlyph}
        title={gone ? "Accepted risk not found" : "Failed to load this section"}
        description={gone ? "It does not exist, or it was accepted on a case you cannot see." : "The accepted risk could not be read. Try again."}
        actionLabel={gone ? "Open the accepted risks" : "Retry"}
        onAction={() => (gone ? navigate(ACCEPTED_RISKS_PATH) : void refetch())}
        backTo={ACCEPTED_RISKS_PATH}
        backLabel="Back to Accepted Risks"
      />
    );
  }
  if (!risk) {
    return (
      <div className="space-y-4" aria-busy="true">
        <EntityPageHeaderSkeleton backTo={ACCEPTED_RISKS_PATH} backLabel="Back to Accepted Risks" descriptionLines={1} />
        <ListSkeleton label={t_i18n("Loading…")} variant="card" rows={3} />
      </div>
    );
  }

  const words = (filter: string, value: string | null) => t_i18n(riskValueLabel(filter, value ?? "unknown") ?? "Not known");
  const link = "text-accent hover:underline";
  return (
    <div className="space-y-4">
      <EntityPageHeader
        backTo={ACCEPTED_RISKS_PATH}
        backLabel="Back to Accepted Risks"
        title={risk.title}
        wrapTitle
        description={riskSentence(risk, formatter)}
        badges={
          <>
            <RiskStatusChip risk={risk} />
            {risk.priority && <CaseSeverityChip severity={risk.priority} />}
            {risk.known_exploited && <KnownExploitedMark />}
          </>
        }
        actions={<AcceptedRiskActions risk={risk} />}
      />
      {!risk.can_change && risk.status === "active" && (
        <p className="content-compact text-default-secondary" data-testid="ctem-accepted-risk-read-only">
          {risk.case && risk.covers.kind !== "everywhere"
            ? t_i18n("Read only: an administrator or a CTEM operator who decides can change it.")
            : t_i18n("Read only: an administrator can change it.")}
        </p>
      )}
      <ToConfirm risk={risk} />

      <Section title={t_i18n("The decision")} testId="ctem-accepted-risk-decision">
        <SettingsReadGrid>
          <SettingsReadField wide label={t_i18n("Reason")} value={risk.reason || t_i18n("No reason was given")} />
          <SettingsReadField label={t_i18n("Whose words the reason is")} value={words("reason_source", risk.reason_source)} />
          <SettingsReadField label={t_i18n("How it was accepted")} value={words("via", risk.accepted_via)} />
          <SettingsReadField label={t_i18n("Accepted by")} value={risk.accepted_by?.name || t_i18n("Not known")} />
          <SettingsReadField label={t_i18n("Accepted on")} value={risk.accepted_at ? <UserTime value={risk.accepted_at} /> : t_i18n("Not known")} />
          <SettingsReadField label={t_i18n("Owner")} value={risk.owner?.name || t_i18n("Unassigned")} />
          <SettingsReadField label={t_i18n("End date")} value={<RiskEnds risk={risk} now={now} />} />
          <SettingsReadField
            wide
            label={t_i18n("Comes from")}
            value={
              <span className="flex flex-wrap gap-x-4 gap-y-1">
                {risk.case ? (
                  <Link to={`/ctem/cases/${risk.case.id}`} className={link}>{risk.case.title}</Link>
                ) : (
                  <span>{risk.origin === "case" ? t_i18n("A case merged or deleted since") : t_i18n("Added directly")}</span>
                )}
                {risk.decision_item_id && (
                  <Link to={workItemPath(risk.decision_item_id)} className={link}>{t_i18n("Open the decision")}</Link>
                )}
              </span>
            }
          />
        </SettingsReadGrid>
      </Section>

      <Section title={t_i18n("What it covers")} testId="ctem-accepted-risk-covered">
        <CoveredTable risk={risk} />
        {risk.sources_read_at && (
          <p className="mt-2 content-compact text-default-secondary">
            {t_i18n("Sources read at {time}", { time: intl.formatTime(risk.sources_read_at, { timeStyle: "short" }) })}
          </p>
        )}
      </Section>

      {risk.status === "active" && (
        <Section title={t_i18n("Signals held now ({count, number})", { count: risk.signals_held })} testId="ctem-accepted-risk-signals">
          {risk.signals.length === 0 ? (
            <p className="content-base text-default-secondary">{t_i18n("No signal is held now.")}</p>
          ) : (
            <ul className="space-y-1.5">
              {risk.signals.map((signal) => (
                <li key={signal.id} className="flex min-w-0 items-baseline gap-2 content-base">
                  <Link to={signalsHref({ signal: signal.id })} className={`min-w-0 ${link}`}>
                    <TruncatedText text={signal.subject_ref} />
                  </Link>
                  <span className="shrink-0 content-compact text-default-secondary">{words("subject", signal.subject_kind)}</span>
                </li>
              ))}
              {risk.signals_held > risk.signals.length && (
                <li className="content-compact text-default-secondary">
                  {t_i18n("and {count, plural, one {# more} other {# more}}", { count: risk.signals_held - risk.signals.length })}
                </li>
              )}
            </ul>
          )}
        </Section>
      )}

      <Section title={t_i18n("History")} testId="ctem-accepted-risk-history">
        <ol className="space-y-3">
          {[...risk.history].reverse().map((event, i) => (
            <li key={`${event.at}-${i}`} className="space-y-0.5 content-base">
              <div className="flex flex-wrap items-baseline gap-x-2">
                <span className="font-medium">{eventText(event, formatter)}</span>
                <span className="content-compact text-default-secondary">
                  {event.actor_name || t_i18n("The platform")}
                  {event.agent_name && event.agent_name !== event.actor_name ? `, ${event.agent_name}` : ""}
                </span>
                <span className="content-compact text-default-secondary"><UserTime value={event.at} /></span>
              </div>
              {event.reason && <p className="break-words text-default-secondary">{event.reason}</p>}
            </li>
          ))}
        </ol>
      </Section>
    </div>
  );
}
