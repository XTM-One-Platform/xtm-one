// SPDX-License-Identifier: Apache-2.0

/**
 * The signals configuration page (#4640, distribution S1b of #4639), reached from the Signals header button
 * "Configuration": `/ctem/signals/configuration/<tab>` (its own route in App.tsx; `/ctem/signals/configuration`
 * and the former `/ctem/signals/sources` redirect to it), with "Back to Signals" first and three tabs.
 *
 * - Sources: one row per integration of a finding source, its intake switch (#4642: off, the integration is never
 *   read and its deliveries keep nothing), the kinds of finding it produces, its open findings of 30 days, its last
 *   sighting, the trigger paths it can feed and its state. Administrators switch the intake; a reader sees it.
 * - Paths: the trigger paths by lens and the sources each one routes (the former signal sources page, #1519),
 *   with the case opening switch.
 * - Destinations: OpenCRQ, OpenCTI and OpenAEV, each off by default and shown as coming until its slice ships.
 */
import { Link, useParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { BackButton } from "@/components/ui/back-button";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { DetailTabs, type DetailTab } from "@/components/ui/detail-tabs";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useCtemSignalPaths, useExposureIntake, useSetExposureIntake, type ExposureIntakeIntegration } from "@/hooks/api/useCtemSignalsApi";
import { useAuth } from "@/hooks/useAuth";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { cn } from "@/lib/utils";
import { CaseOpeningSwitch } from "../CaseOpeningSwitch";
import { SignalSourcesPanel } from "./SignalSourcesPanel";
import {
  CONFIGURATION_TABS,
  configurationHref,
  DESTINATION_MODULES,
  DESTINATION_PURPOSE,
  FINDING_KIND_LABEL,
  findingKindLabel,
  INTAKE_STATE_LABEL,
  intakeRowState,
  readConfigurationTab,
  type ConfigurationTab,
  type DestinationModule,
  type IntakeRowState,
} from "./signals-configuration";
import { SIGNALS_PATH } from "./signals-route";

/** The tab labels. @i18n-keys */
const TAB_LABEL = { sources: "Sources", paths: "Paths", destinations: "Destinations" } as const satisfies Record<ConfigurationTab, string>;
const TAB_GLYPH = { sources: "satellite-dish", paths: "route", destinations: "send" } as const;

const STATE_ICON: Record<IntakeRowState, { icon: "circle-check" | "circle-x" | "circle-alert" | "circle-plus"; className: string }> = {
  on: { icon: "circle-check", className: "text-feedback-success-primary" },
  off: { icon: "circle-x", className: "text-default-secondary" },
  error: { icon: "circle-alert", className: "text-feedback-error-primary" },
  not_connected: { icon: "circle-plus", className: "text-default-secondary" },
};

function providerName(provider: string): string {
  return CTEM_PRODUCT_INFO[provider]?.name ?? INTEGRATION_PROVIDER_NAMES[provider] ?? provider;
}

export default function SignalsConfiguration() {
  const { t_i18n } = useFormatter();
  const { tab: segment } = useParams();
  const tab = readConfigurationTab(segment);
  // Each tab names its own route: the page sits under /ctem/signals, so the bar never derives it from the path.
  const tabs: DetailTab<ConfigurationTab>[] = CONFIGURATION_TABS.map((key) => ({
    key,
    label: TAB_LABEL[key],
    glyph: TAB_GLYPH[key],
    to: configurationHref(key),
    testId: `ctem-signals-configuration-tab-${key}`,
  }));
  return (
    <div className="space-y-4" data-testid="ctem-signals-configuration-page">
      <BackButton to={SIGNALS_PATH} label="Back to Signals" />
      <ListPageHeader
        title={t_i18n("Signals configuration")}
        info={t_i18n("Where the findings come from, which trigger paths route them to the exposure management loop, and which modules they are pushed to.")}
        infoLabel={t_i18n("About the signals configuration")}
        actions={tab === "paths" ? <CaseOpeningSwitch testId="ctem-signal-sources-case-opening" /> : undefined}
      />
      <DetailTabs tabs={tabs} active={tab} ariaLabel={t_i18n("Signals configuration")} testId="ctem-signals-configuration-tabs" />
      {tab === "sources" && <SourcesTab />}
      {tab === "paths" && (
        <div data-testid="ctem-signal-sources-page">
          <SignalSourcesPanel />
        </div>
      )}
      {tab === "destinations" && <DestinationsTab />}
    </div>
  );
}

/** One integration's intake switch: administrators switch it, a reader sees it disabled with the reason. */
function IntakeSwitch({ row }: { row: ExposureIntakeIntegration }) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const { toast } = useToast();
  const set = useSetExposureIntake();
  const label = t_i18n("Read findings from {name}", { name: row.name });
  const control = (
    <Switch
      checked={row.enabled}
      disabled={!isAdmin || set.isPending}
      aria-label={label}
      onCheckedChange={(enabled) =>
        set.mutate(
          { integrationId: row.integration_id, enabled },
          {
            onSuccess: () => toast({ title: enabled ? t_i18n("Intake on") : t_i18n("Intake off"), variant: "success" }),
            onError: (err) => toast({ title: t_i18n("The intake was not changed"), description: err.message, variant: "error" }),
          },
        )
      }
      data-testid="ctem-signals-intake-switch"
    />
  );
  if (isAdmin) return control;
  return (
    <Tip content={t_i18n("Only an administrator switches the intake")}>
      <span tabIndex={0} className="inline-flex rounded-sm">{control}</span>
    </Tip>
  );
}

function SourcesTab() {
  const { t_i18n } = useFormatter();
  const { count } = useNumberFormat();
  const { isAdmin } = useAuth();
  const intake = useExposureIntake(isAdmin);
  const { data: pathData } = useCtemSignalPaths();
  const pathLabel = new Map((pathData?.paths ?? []).map((p) => [p.id, p.label]));
  const rows = intake.data?.integrations ?? [];
  if (!isAdmin) {
    return (
      <p className="content-base text-default-secondary" data-testid="ctem-signals-sources-admin-only">
        {t_i18n("Only an administrator sees the integrations of each source and switches their intake.")}
      </p>
    );
  }
  const kindsText = (r: ExposureIntakeIntegration) => (r.kinds ?? []).map((k) => t_i18n(findingKindLabel(k))).join(", ");
  const pathsText = (r: ExposureIntakeIntegration) => (r.paths ?? []).map((p) => pathLabel.get(p) ?? p).join(", ");
  const columns: DataTableColumn<ExposureIntakeIntegration>[] = [
    {
      key: "name",
      header: "Integration",
      cell: (r) => (
        <span className="flex min-w-0 max-w-[10rem] items-center gap-2 @6xl:max-w-[16rem]">
          <ProviderLogo provider={r.provider} className="size-4 shrink-0" decorative />
          <span className="min-w-0">
            <TruncatedText text={r.name} className="block" />
            <span className="block truncate content-compact text-default-secondary">{providerName(r.provider)}</span>
          </span>
        </span>
      ),
      sortValue: (r) => r.name.toLowerCase(),
      csv: (r) => r.name,
    },
    {
      key: "intake",
      header: "Intake",
      hint: "Off: the integration is never read and its deliveries keep nothing",
      cell: (r) => <IntakeSwitch row={r} />,
      sortValue: (r) => (r.enabled ? 1 : 0),
      csv: (r) => (r.enabled ? "on" : "off"),
      interactive: true,
    },
    {
      key: "kinds",
      header: "Produces",
      // Produces takes the free width and cuts its text: 10rem in the 844 px card at 1080, more from the table's 72rem
      // container width, so the table never scrolls sideways in en/fr/es/ja (UX r1 B3 on #4670, measured in the lab).
      cell: (r) => <TruncatedText text={kindsText(r) || "-"} className="max-w-[10rem] @6xl:max-w-[36rem]" />,
      sortValue: (r) => kindsText(r),
      csv: (r) => kindsText(r),
      hideable: true,
      fill: true,
    },
    {
      key: "findings",
      header: "Findings (30 days)",
      align: "right",
      cell: (r) => <span className="tabular-nums">{count(r.findings_30d ?? 0)}</span>,
      sortValue: (r) => r.findings_30d ?? 0,
      csv: (r) => r.findings_30d ?? 0,
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "last_seen",
      header: "Last finding",
      cell: (r) => <DateTimeCell value={r.last_seen_at ?? null} />,
      sortValue: (r) => r.last_seen_at ?? "",
      csv: (r) => r.last_seen_at ?? "",
      firstSort: "desc",
      hideable: true,
      // Steps aside below 56rem (the 844 px card at 1080), still in the Columns pill and the CSV (UX r1 B3 on #4670).
      hideBelow: "4xl",
    },
    {
      key: "paths",
      header: "Trigger paths",
      cell: (r) => <TruncatedText text={pathsText(r) || "-"} className="max-w-[14rem]" />,
      sortValue: (r) => (r.paths ?? []).length,
      csv: (r) => pathsText(r),
      hideable: true,
      defaultHidden: true,
    },
    {
      key: "state",
      header: "State",
      cell: (r) => {
        const state = intakeRowState(r);
        const icon = STATE_ICON[state];
        return (
          <span className="flex items-center gap-1.5" data-testid="ctem-signals-intake-state" data-state={state}>
            <Icon name={icon.icon} size={16} className={cn("shrink-0", icon.className)} aria-hidden />
            {t_i18n(INTAKE_STATE_LABEL[state])}
          </span>
        );
      },
      sortValue: (r) => intakeRowState(r),
      csv: (r) => intakeRowState(r),
    },
  ];
  return (
    <DataTable
      rows={rows}
      columns={columns}
      rowKey={(r) => r.integration_id}
      searchFields={(r) => [r.name, providerName(r.provider), kindsText(r)]}
      searchPlaceholder={t_i18n("Search integration")}
      filters={[
        {
          key: "kind",
          label: "Produces",
          values: (r) => r.kinds ?? [],
          options: Object.entries(FINDING_KIND_LABEL).map(([value, label]) => ({ value, label: t_i18n(label) })),
        },
        {
          key: "state",
          label: "State",
          values: (r) => [intakeRowState(r)],
          options: (Object.keys(INTAKE_STATE_LABEL) as IntakeRowState[]).map((s) => ({ value: s, label: t_i18n(INTAKE_STATE_LABEL[s]) })),
        },
      ]}
      defaultSort={{ key: "name", direction: "asc" }}
      defaultPageSize={25}
      exportName="ctem-signals-sources"
      urlKey="src_"
      isLoading={intake.isLoading}
      isError={intake.isError}
      onRetry={() => intake.refetch()}
      emptyLabel={t_i18n("No integration of a finding source is connected")}
      emptyContent={
        <p className="content-base text-default-secondary">
          {t_i18n("No integration of a finding source is connected")}.{" "}
          <Link to="/integrations" className="text-accent hover:underline">
            {t_i18n("Connect an integration")}
          </Link>
        </p>
      }
      rowTestId="ctem-signals-intake-row"
    />
  );
}

function DestinationCard({ module }: { module: DestinationModule }) {
  const { t_i18n } = useFormatter();
  return (
    <Card data-testid="ctem-signals-destination" data-module={module} className="flex flex-col">
      <CardHeader className="flex flex-row items-center justify-between gap-3 space-y-0">
        <CardTitle className="flex min-w-0 items-center gap-2">
          <ProviderLogo provider={module} className="size-5 shrink-0" decorative />
          <span className="truncate">{providerName(module)}</span>
        </CardTitle>
        <Badge variant="outline" data-testid="ctem-signals-destination-coming">{t_i18n("Coming")}</Badge>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        <p className="text-default-secondary">{t_i18n(DESTINATION_PURPOSE[module])}</p>
        <div className="mt-auto flex items-center justify-between gap-3">
          <span className="text-default-secondary">{t_i18n("Off")}</span>
          <Tip content={t_i18n("This destination ships in a coming release")}>
            <span tabIndex={0} className="inline-flex rounded-sm">
              <Switch checked={false} disabled aria-label={t_i18n("Push findings to {module}", { module: providerName(module) })} />
            </span>
          </Tip>
        </div>
      </CardContent>
    </Card>
  );
}

function DestinationsTab() {
  const { t_i18n } = useFormatter();
  return (
    // The @container makes @3xl:grid-cols-3 apply: three cards side by side at 1080 and 1728 (UX r1 B4 on #4670).
    <div className="@container space-y-3" data-testid="ctem-signals-destinations">
      <p className="content-base text-default-secondary">
        {t_i18n("Push the findings of your sources to the other modules of the XTM Platform. Every destination is off by default.")}
      </p>
      <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-3">
        {DESTINATION_MODULES.map((m) => (
          <DestinationCard key={m} module={m} />
        ))}
      </div>
    </div>
  );
}
