// SPDX-License-Identifier: Apache-2.0

/**
 * The Overview tab of the signals configuration (#4686 slice 3c), its first tab: what needs an administrator's action
 * (sources in error, webhooks waiting for their secret, trigger paths no source records, destinations failing), then
 * the flow of the last 30 days, from the sources to the trigger paths to the destinations. Plain counts, never N/N.
 * With no source added yet it is the first-run state: one action, "Add source".
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Icon, type IconName } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Skeleton } from "@/components/ui/skeleton";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useCtemAddedSources, useCtemSignalPaths, useDestinationModules, type CtemAddedSource } from "@/hooks/api/useCtemSignalsApi";
import { useAuth } from "@/hooks/useAuth";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { AddSourceDialog } from "./AddSourceDialog";
import { configurationHref, DESTINATION_MODULES, DESTINATION_STATE_LABEL } from "./signals-configuration";
import { flowPaths, flowSources, needsAction, nothingNeedsAction, type FlowEntry } from "./signals-overview-model";
import { addedSourceName, providerDisplayName } from "./signals-sources-model";

/** The busiest sources the flow names; the rest are summed on one line. */
const FLOW_SOURCES = 8;

function ActionRow({ icon, tone, text, to, testId }: { icon: IconName; tone: string; text: string; to: string; testId: string }) {
  const { t_i18n } = useFormatter();
  return (
    <li className="flex items-center justify-between gap-3 border-b border-elevation-subtle-soft py-2 last:border-b-0" data-testid={testId}>
      <span className="flex min-w-0 items-center gap-2">
        <Icon name={icon} size={16} className={cn("shrink-0", tone)} aria-hidden />
        <span className="min-w-0">{text}</span>
      </span>
      <Link to={to} className="shrink-0 rounded-sm text-accent hover:underline">
        {t_i18n("Review")}
      </Link>
    </li>
  );
}

function FlowColumn({ title, entries, others, empty, testId }: { title: string; entries: FlowEntry[]; others?: number; empty: string; testId: string }) {
  const { t_i18n } = useFormatter();
  const { count } = useNumberFormat();
  return (
    <section className="min-w-0 space-y-2" data-testid={testId}>
      <h3 className="content-compact font-medium text-default-secondary">{title}</h3>
      {entries.length === 0 ? (
        <p className="content-base text-default-secondary">{empty}</p>
      ) : (
        <ul className="space-y-1">
          {entries.map((e) => (
            <li key={e.key} className="flex items-center justify-between gap-3 content-base" data-testid={`${testId}-entry`}>
              <TruncatedText text={e.label} className="min-w-0" />
              <span className={cn("shrink-0 tabular-nums", e.count === 0 && "text-default-secondary")}>{count(e.count)}</span>
            </li>
          ))}
          {!!others && (
            <li className="flex items-center justify-between gap-3 content-base text-default-secondary">
              <span>{t_i18n("Other sources")}</span>
              <span className="shrink-0 tabular-nums">{count(others)}</span>
            </li>
          )}
        </ul>
      )}
    </section>
  );
}

export function SignalsOverviewTab() {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const [adding, setAdding] = useState(false);
  const paths = useCtemSignalPaths();
  const busiest = useCtemAddedSources({ sort: "findings:desc", offset: 0, limit: FLOW_SOURCES * 2 }, isAdmin);
  const destinations = useDestinationModules(isAdmin);
  const destinationState = new Map((destinations.data?.modules ?? []).map((d) => [d.module as string, d.state]));
  const inError = useCtemAddedSources({ states: ["error"], offset: 0, limit: 1 }, isAdmin);
  if (!isAdmin) {
    return (
      <p className="content-base text-default-secondary" data-testid="ctem-signals-overview-admin-only">
        {t_i18n("Only an administrator sees and changes the signal sources.")}
      </p>
    );
  }
  if (paths.isLoading || busiest.isLoading) {
    return <Skeleton className="h-48 w-full" data-testid="ctem-signals-overview-loading" />;
  }
  const pathList = paths.data?.paths ?? [];
  const added = busiest.data?.total ?? 0;
  if (added === 0) {
    return (
      <Card data-testid="ctem-signals-overview-first-run">
        <AddSourceDialog open={adding} onOpenChange={setAdding} />
        <CardContent className="space-y-3 pt-6 content-base">
          <p className="text-default-secondary">
            {t_i18n("No signal source added. Add the integrations you want signals from, then route them to trigger paths.")}
          </p>
          <Button className="gap-1.5" onClick={() => setAdding(true)} data-testid="ctem-signals-overview-add-source">
            <Icon name="plus" size={16} aria-hidden />
            {t_i18n("Add your first source")}
          </Button>
        </CardContent>
      </Card>
    );
  }
  const actions = needsAction(pathList, inError.data?.total ?? 0);
  const nameOf = (s: CtemAddedSource) => addedSourceName(s, providerDisplayName);
  const sources = flowSources(busiest.data?.sources ?? [], nameOf, FLOW_SOURCES);
  const flow = flowPaths(pathList, (p) => t_i18n(p.label));
  const signals = flow.reduce((sum, e) => sum + e.count, 0);
  return (
    <div className="space-y-4" data-testid="ctem-signals-overview">
      <Card>
        <CardHeader>
          <CardTitle>{t_i18n("Needs action")}</CardTitle>
        </CardHeader>
        <CardContent className="content-base">
          {nothingNeedsAction(actions) ? (
            <p className="flex items-center gap-2" data-testid="ctem-signals-overview-all-good">
              <Icon name="circle-check" size={16} className="text-feedback-success-primary" aria-hidden />
              {t_i18n("Nothing needs your action: every source reads and every trigger path is fed.")}
            </p>
          ) : (
            <ul>
              {actions.sourcesInError > 0 && (
                <ActionRow
                  icon="circle-alert"
                  tone="text-feedback-error-primary"
                  text={t_i18n("{count, plural, one {# source in error} other {# sources in error}}", { count: actions.sourcesInError })}
                  to={configurationHref("sources", "?src_f_state=error")}
                  testId="ctem-signals-overview-sources-error"
                />
              )}
              {actions.webhooksWaiting > 0 && (
                <ActionRow
                  icon="clock"
                  tone="text-feedback-warning-primary"
                  text={t_i18n("{count, plural, one {# webhook waits for its secret} other {# webhooks wait for their secret}}", { count: actions.webhooksWaiting })}
                  to={configurationHref("paths")}
                  testId="ctem-signals-overview-webhooks-waiting"
                />
              )}
              {actions.pathsWithoutSource.length > 0 && (
                <ActionRow
                  icon="route"
                  tone="text-default-secondary"
                  text={t_i18n("{count, plural, one {# trigger path has no source} other {# trigger paths have no source}}", { count: actions.pathsWithoutSource.length })}
                  to={configurationHref("paths")}
                  testId="ctem-signals-overview-paths-unfed"
                />
              )}
              {actions.destinationsFailing > 0 && (
                <ActionRow
                  icon="send"
                  tone="text-feedback-error-primary"
                  text={t_i18n("{count, plural, one {# destination failing} other {# destinations failing}}", { count: actions.destinationsFailing })}
                  to={configurationHref("destinations")}
                  testId="ctem-signals-overview-destinations-failing"
                />
              )}
            </ul>
          )}
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>{t_i18n("Last 30 days")}</CardTitle>
          <p className="content-base text-default-secondary">
            {t_i18n("{count, plural, =0 {No signal recorded} one {# signal recorded} other {# signals recorded}}", { count: signals })}
          </p>
        </CardHeader>
        <CardContent className="@container">
          <div className="grid grid-cols-1 gap-6 @3xl:grid-cols-[1fr_auto_1fr_auto_1fr] @3xl:items-start">
            <FlowColumn title={t_i18n("Sources")} entries={sources.shown} others={sources.others} empty={t_i18n("No source recorded a finding")} testId="ctem-signals-overview-flow-sources" />
            <Icon name="arrow-right" size={16} className="hidden self-center text-default-secondary @3xl:block" aria-hidden />
            <FlowColumn title={t_i18n("Trigger paths")} entries={flow} empty={t_i18n("No trigger path")} testId="ctem-signals-overview-flow-paths" />
            <Icon name="arrow-right" size={16} className="hidden self-center text-default-secondary @3xl:block" aria-hidden />
            <section className="min-w-0 space-y-2" data-testid="ctem-signals-overview-flow-destinations">
              <h3 className="content-compact font-medium text-default-secondary">{t_i18n("Destinations")}</h3>
              <ul className="space-y-1">
                {DESTINATION_MODULES.map((m) => (
                  <li key={m} className="flex items-center justify-between gap-3 content-base">
                    <span className="flex min-w-0 items-center gap-2">
                      <ProviderLogo provider={m} className="size-4 shrink-0" decorative />
                      <TruncatedText text={providerDisplayName(m)} className="min-w-0" />
                    </span>
                    <span className="shrink-0 text-default-secondary" data-testid="ctem-signals-overview-destination-state">
                      {(() => {
                        const state = destinationState.get(m);
                        return state ? t_i18n(DESTINATION_STATE_LABEL[state]) : "-";
                      })()}
                    </span>
                  </li>
                ))}
              </ul>
              <p className="content-compact text-default-secondary">{t_i18n("Nothing is pushed until a destination is turned on.")}</p>
            </section>
          </div>
          <p className="mt-4 content-compact text-default-secondary" data-testid="ctem-signals-overview-added">
            {t_i18n("{count, plural, one {# source added} other {# sources added}}", { count: added })}
            {" · "}
            <Link to={configurationHref("sources")} className="rounded-sm text-accent hover:underline">
              {t_i18n("Open the sources")}
            </Link>
          </p>
        </CardContent>
      </Card>
    </div>
  );
}
