// SPDX-License-Identifier: Apache-2.0

/**
 * The settings of one trigger path, on the path page (#4686 slice 3b; the side panel of #1445 it replaces). A row's
 * opened configuration is `SourceConfig` (SourceConfigPanel.tsx, #2740): one sectioned skeleton per source kind.
 *
 * One paginated table of every source the path can be fed by, connected or not, with its kind, integration, run-as,
 * status, 30-day signals and last signal, filtered by provider and status. A row opens its configuration in place:
 * - every connected source: "Use on this path", the per path exclusion of the organization profile
 *   (`signal_sources.excluded`); taking it off this path never turns it off for its other paths;
 * - a scheduled pass of the profile (attack surface, evidence health): its organization-wide switch, the
 *   integrations it runs on, the paths it also feeds and, for the attack surface pass, a pointer when no owned domain
 *   or range is set;
 * - a source XTM One provisions in its platform (the OpenAEV and OpenCTI live listeners, the PIR playbook, #2434):
 *   per integration its switch, run-as, status and reason (`PlatformSourceControls`); the PIR playbook its PIRs;
 * - a provider with no integration here: Connect, the integration creation flow;
 * - a generic signed webhook source (#2506): its switch on the row, and its configure / rotate / test dialog
 *   (`WebhookSourceDialog`); "Add a custom webhook source" creates one, off.
 *
 * Every write is an organization profile save, so administrators only: a reader sees the same states without
 * controls.
 */
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CompactFigure } from "@/components/ui/compact-figure";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { profileFieldHref } from "@/lib/organization-profile-tabs";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import {
  type CtemPlatformSource,
  type CtemSignalPath,
  type CtemSignalPathSource,
  type CtemWebhookSource,
  useCtemPlatformSources,
  useCtemWebhookSources,
  useSetCtemSourceUse,
  useUpdateCtemWebhookSource,
} from "@/hooks/api/useCtemSignalsApi";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { type OrganizationProfile, useOrganizationContext, usePatchOrganizationContext } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { PlatformSourceEnableDialog, RunAsName } from "./PlatformSourceControls";
import { integrationNamesById, sourceErrorLines, sourceReasonLine } from "./platform-sources";
import { SourceConfig } from "./SourceConfigPanel";
import { WebhookSourceDialog } from "./WebhookSourceDialog";
import {
  SOURCE_SHEET_COLUMN_WIDTH,
  SOURCE_KIND_LABEL,
  sourceKindText,
  type SourceState,
  sourceShortName,
  sourceIntegrationList,
  sourceDisplayState,
  sourceIntegrationNames,
  sourceKey,
  sourceStateIcon,
  noDeliveryYet,
  webhookIncomplete,
  connectHref,
  connectNeedsAdmin,
  profilePassField,
} from "./signal-sources";

function providerName(provider: string): string {
  return CTEM_PRODUCT_INFO[provider]?.name ?? INTEGRATION_PROVIDER_NAMES[provider] ?? provider;
}

interface SourceTableRow {
  key: string;
  source: CtemSignalPathSource;
  state: SourceState;
  name: string;
  /** The integrations it runs on, by name (a source XTM One provisions), joined. */
  integration: string;
  /** The same integrations, one name each: the cell shows the first and +N (UX round 1 on #2741, B4). */
  integrations: string[];
  /** The run-as user ids of its enabled platform lines, joined (a source XTM One provisions). */
  runAs: string;
}

/**
 * The Integrations cell of a row naming none (#3934): a webhook has its own receiver; a connected scheduled pass that
 * runs on no integration of its provider says the pass is not set up, never "No integration" beside its state; "No
 * integration" stays for a provider with none connected. @i18n-keys
 */
const EMPTY_INTEGRATION_LABEL = { webhook: "Its own receiver", pass: "Pass not set up", none: "No integration" } as const;

function emptyIntegrationLabel(row: { state: SourceState; source: CtemSignalPathSource }): string {
  if (row.source.kind === "webhook") return EMPTY_INTEGRATION_LABEL.webhook;
  if (profilePassField(row.source) && row.state !== "not_connected") return EMPTY_INTEGRATION_LABEL.pass;
  return EMPTY_INTEGRATION_LABEL.none;
}

/** The sort order of the states: what needs a look first. */
const STATE_RANK: Record<SourceState, number> = { error: 0, bound: 1, waiting: 2, no_organization: 2, off: 3, not_configured: 4, not_set_up: 4, excluded: 5, not_connected: 6 };

function stateLabel(state: SourceState): string {
  return sourceStateIcon(state)?.label ?? "Not connected";
}

/** What a webhook listener that reads On still lacks: a first verified delivery (#2736), or the event it reads (#6860). @i18n-keys */
const DELIVERY_LABEL = { none_yet: "On, no delivery yet", incomplete: "Webhook incomplete" } as const;

function rowStateLabel(row: { state: SourceState; source: CtemSignalPathSource }): string {
  if (row.state !== "bound") return stateLabel(row.state);
  if (noDeliveryYet(row.source)) return DELIVERY_LABEL.none_yet;
  return webhookIncomplete(row.source) ? DELIVERY_LABEL.incomplete : stateLabel(row.state);
}

function toggleSet(prev: ReadonlySet<string>, key: string): ReadonlySet<string> {
  const next = new Set(prev);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  return next;
}

function ownLines(source: CtemSignalPathSource, platform: readonly CtemPlatformSource[]): CtemPlatformSource[] {
  return platform.filter((s) => s.provider === source.provider && s.kind === source.kind);
}

function runAsUsers(source: CtemSignalPathSource, platform: readonly CtemPlatformSource[]): string {
  return [...new Set(ownLines(source, platform).filter((s) => s.enabled && s.run_as_user_id).map((s) => s.run_as_user_id as string))].join(",");
}

/**
 * The reason lines of a row, one per integration and named (UX round 1 on #2653, B1): each reason ends with its
 * full stop, then its fix in the reader's language and the last attempt (B2). An error reads the path answer
 * (#2637), so a reader without the platform list reads why too; a Not configured row its platform lines.
 */
function useReasonLines(row: SourceTableRow, platformSources: readonly CtemPlatformSource[]): string[] {
  const { t_i18n, intl } = useFormatter();
  const formatTime = (iso: string) => intl.formatDate(iso, { dateStyle: "medium", timeStyle: "short" });
  const own = ownLines(row.source, platformSources);
  const names = integrationNamesById(row.source, own);
  // An error first: refused calls (#7523) are newer than what the last accepted one left.
  const fromPath = row.state === "error" ? sourceErrorLines(row.source, names, t_i18n, formatTime) : [];
  if (fromPath.length > 0) return fromPath;
  if (row.source.last_error) return [row.source.last_error];
  return own.map((s) => sourceReasonLine(s, s.integration_name, t_i18n)).filter(Boolean);
}

/** The status of a row: the one state word of the path list (A4), with its reasons in its tooltip, one line each. */
function SourceStatus({ row, platformSources }: { row: SourceTableRow; platformSources: readonly CtemPlatformSource[] }) {
  const { t_i18n } = useFormatter();
  // A webhook that leaves out the event is a warning, never the green check of a source that works (#6860).
  const icon =
    rowStateLabel(row) === DELIVERY_LABEL.incomplete
      ? ({ icon: "triangle-alert", className: "text-feedback-warning-primary" } as const)
      : sourceStateIcon(row.state);
  const lines = useReasonLines(row, platformSources);
  // A one-word status wraps rather than being cut (UX round 1 on #2653, B3).
  const word = (
    <span className="flex min-w-0 items-center gap-1" data-testid="ctem-path-source-state">
      {icon && <Icon name={icon.icon} size={16} className={cn("shrink-0", icon.className)} aria-hidden />}
      <span className="min-w-0 break-words">{t_i18n(rowStateLabel(row))}</span>
    </span>
  );
  if (lines.length === 0) return word;
  const content = (
    <span className="flex flex-col gap-1" data-testid="ctem-path-source-reasons">
      {lines.map((line) => (
        <span key={line}>{line}</span>
      ))}
    </span>
  );
  return <Tip content={content}>{word}</Tip>;
}

/** The settings of one trigger path, a section of its page: every source it can be fed by, configured in place. */
export function SignalPathSettings({
  path,
  paths,
  connected,
  onOpenPath,
  initialSource,
}: {
  path: CtemSignalPath;
  paths: readonly CtemSignalPath[];
  connected: ReadonlySet<string>;
  /** The key of the source whose row opens with the page (UX round 1 on #3041, B1): read from the page's URL. */
  initialSource?: string | null;
  /** Opens the page of another path: a path chip of an opened source (#2784). */
  onOpenPath?: (pathId: string) => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const { data } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const qc = useQueryClient();
  const profile = data?.profile;
  const labels = Object.fromEntries(paths.map((p) => [p.id, t_i18n(p.label)]));
  // Every CTEM right reads the platform and webhook sources (#5130): a viewer sees them read only, never a secret.
  const { data: platform } = useCtemPlatformSources();
  const platformSources = platform?.sources ?? [];
  const [enabling, setEnabling] = useState<CtemPlatformSource | null>(null);
  // The webhook sources (#2506): the configure dialog and the switch stay an administrator's.
  const { data: hooks } = useCtemWebhookSources();
  const webhookById = new Map((hooks?.sources ?? []).map((w) => [w.id, w]));
  const updateHook = useUpdateCtemWebhookSource();
  const [hookDialog, setHookDialog] = useState<{ source: CtemWebhookSource | null } | null>(null);
  const [opened, setOpened] = useState<ReadonlySet<string>>(() => new Set(initialSource ? [initialSource] : []));
  const { count: formatCount, exactCount } = useNumberFormat();
  const { intl } = useFormatter();
  // The integrations a listener XTM One does not provision runs on (GitHub, Aikido), named on its row (#2736).
  const { data: integrations = [] } = useIntegrations();

  const onSave = (next: Partial<OrganizationProfile>, done: string) => {
    if (!profile || !isAdmin) return;
    save.mutate(
      // #1752: the changed fields alone travel, never the asset rows.
      { fields: next, revision: data?.revision ?? null },
      {
        onSuccess: () => {
          // The paths read the saved profile: status, sources and the connected count follow at once.
          void qc.invalidateQueries({ queryKey: ["ctem-signals", "paths"] });
          toast({ title: done, variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("The organization profile was not saved"), description: err.message, variant: "error" }),
      },
    );
  };

  const sourceUse = useSetCtemSourceUse();
  const onUse = (key: string, use: boolean) => {
    if (!isAdmin) return;
    sourceUse.mutate(
      { trigger_path: path.id, source_key: key, used: use },
      {
        // Success is the state read back, never the write alone (#6987).
        onSuccess: ({ used }) =>
          used === use
            ? toast({ title: use ? t_i18n("Source used on this path") : t_i18n("Source taken off this path"), variant: "success" })
            : toast({ title: t_i18n("The source was not changed on this path"), variant: "error" }),
        onError: (err) => toast({ title: t_i18n("The source was not changed on this path"), description: err.message, variant: "error" }),
      },
    );
  };

  const toggleHook = (id: string, enabled: boolean) =>
    updateHook.mutate(
      { id, enabled },
      {
        onSuccess: () => toast({ title: enabled ? t_i18n("Webhook source on") : t_i18n("Webhook source off"), variant: "success" }),
        onError: (err) => toast({ title: t_i18n("The webhook source was not saved"), description: err.message, variant: "error" }),
      },
    );

  const navigate = useNavigate();
  // Every source of the path, a provider with no integration here included: the detail is where it is found (#2506).
  const rows: SourceTableRow[] = (path.sources ?? []).map((source) => ({
    key: sourceKey(source),
    source,
    state: sourceDisplayState(source, connected, platformSources),
    // The name the list chip shows, so both say the same (UX advisory A1 on #2741); the kind word is its own column.
    name: sourceShortName(source, path.id, providerName, t_i18n),
    // A scheduled pass is named by the integrations its pass runs on, as its opened row's Runs on (#3934).
    integration: sourceIntegrationNames(source, platformSources, integrations, profile),
    integrations: sourceIntegrationList(source, platformSources, integrations, profile),
    runAs: runAsUsers(source, platformSources),
  }));
  // The header's summary (#2822): how many sources wait for their webhook and how many are not connected.
  const waitingCount = rows.filter((r) => r.state === "waiting" || (r.state === "bound" && noDeliveryYet(r.source))).length;
  const incompleteCount = rows.filter((r) => r.state === "bound" && !noDeliveryYet(r.source) && webhookIncomplete(r.source)).length;
  // #3040: counted per integration: a source with no integration counts one, and every integration of a source that is
  // not connected counts one more (a source fed by four integrations, one of them disconnected, reads "1 not connected").
  const notConnectedCount =
    rows.filter((r) => r.state === "not_connected").length +
    new Set(
      rows.flatMap((r) => (r.state === "not_connected" ? [] : (r.source.integrations ?? []).filter((i) => i.status !== "connected").map((i) => i.id))),
    ).size;
  const missing = [
    ...(waitingCount
      ? [t_i18n("{count, plural, one {# source waiting for its webhook} other {# sources waiting for their webhook}}", { count: waitingCount })]
      : []),
    ...(incompleteCount
      ? [t_i18n("{count, plural, one {# source with an incomplete webhook} other {# sources with an incomplete webhook}}", { count: incompleteCount })]
      : []),
    ...(rows.some((r) => r.state === "no_organization") ? [t_i18n("No organization monitored")] : []),
    ...(notConnectedCount ? [t_i18n("{count, plural, one {# not connected} other {# not connected}}", { count: notConnectedCount })] : []),
  ];
  const firstToFix = rows.find((r) => r.state === "waiting" || r.state === "no_organization" || (r.state === "bound" && (noDeliveryYet(r.source) || webhookIncomplete(r.source))));
  const columns: DataTableColumn<SourceTableRow>[] = [
    {
      key: "name",
      header: "Source",
      sortValue: (row) => row.name,
      csv: (row) => row.name,
      // Line 2: the event it listens to (#2736), so the row says what the source is without opening it.
      cell: (row) => (
        <span className="flex min-w-0 items-center gap-2">
          <ProviderLogo provider={row.source.provider} className="size-4 shrink-0" decorative />
          <span className="flex min-w-0 flex-col">
            {/* The full name in the DS tooltip when the cell cuts it (UX round 1 on #2509, B2). */}
            <Tip content={row.name}>
              <span className="min-w-0 truncate font-medium" data-testid="ctem-path-source-name">
                {row.name}
              </span>
            </Tip>
            {row.source.event && (
              <Tip content={t_i18n(row.source.event)}>
                <span className="min-w-0 truncate content-caption text-default-secondary" data-testid="ctem-path-source-event">
                  {t_i18n(row.source.event)}
                </span>
              </Tip>
            )}
          </span>
        </span>
      ),
    },
    {
      key: "kind",
      header: "Kind",
      hideable: true,
      // One word repeated on most rows (#2822): one click away in Columns, never drawn by default.
      defaultHidden: true,
      // Fixed widths on every column but Source, which takes the free width (UX round 1 on #2509, B2). A long kind label
      // wraps whole onto two lines inside the 40 px row (es, UX round 2 on #3974, A2); no break-words, so a word never
      // breaks mid-word (lab retest of #3966, D1).
      width: SOURCE_SHEET_COLUMN_WIDTH.kind,
      // The kind word alone, whole (UX round 1 on #2741, B4): what tells two rows apart is in the Source name.
      sortValue: (row) => t_i18n(SOURCE_KIND_LABEL[row.source.kind]),
      csv: (row) => sourceKindText(t_i18n, row.source),
      cell: (row) => (
        <span className="text-default-secondary" data-testid="ctem-path-source-kind">
          {t_i18n(SOURCE_KIND_LABEL[row.source.kind])}
        </span>
      ),
    },
    {
      key: "integration",
      header: "Integrations",
      hideable: true,
      hideBelow: "4xl",
      // The first integration name reads whole (UX advisory A5 on #2741), a few px given to Source (#3974, B1).
      width: SOURCE_SHEET_COLUMN_WIDTH.integration,
      sortValue: (row) => row.integration,
      csv: (row) => row.integration,
      // "No integration" in words, never "None" beside a status (#2736).
      // A list in a narrow cell: the first name and +N, the whole list in the DS tooltip, never a comma run cut
      // (UX round 1 on #2741, B4).
      cell: (row) =>
        row.integrations.length > 0 ? (
          <Tip content={row.integration}>
            <span className="flex min-w-0 items-center gap-1" data-testid="ctem-path-source-integration">
              <span className="min-w-0 truncate" data-testid="ctem-path-source-integration-first">{row.integrations[0]}</span>
              {row.integrations.length > 1 && (
                <span className="shrink-0 tabular-nums text-default-secondary" data-testid="ctem-path-source-integration-more">
                  {t_i18n("+{count}", { count: row.integrations.length - 1 })}
                </span>
              )}
            </span>
          </Tip>
        ) : (
          <span className="truncate text-default-secondary" data-testid="ctem-path-source-integration">
            {t_i18n(emptyIntegrationLabel(row))}
          </span>
        ),
    },
    {
      key: "run_as",
      header: "Run as",
      hideable: true,
      hideBelow: "6xl",
      width: SOURCE_SHEET_COLUMN_WIDTH.run_as,
      sortValue: (row) => row.runAs,
      csv: (row) => row.runAs,
      cell: (row) => (row.runAs ? <RunAsName ids={row.runAs} /> : <span className="text-default-secondary">{t_i18n("None")}</span>),
    },
    {
      key: "status",
      header: "Status",
      // Room for the longest state word in en/fr/es/ja; a longer one wraps, never cut (UX round 1 on #2653, B3).
      width: SOURCE_SHEET_COLUMN_WIDTH.status,
      sortValue: (row) => STATE_RANK[row.state],
      csv: (row) => t_i18n(rowStateLabel(row)),
      // A source not connected shows its next step on its row (#2822): Connect, never a passive word.
      cell: (row) =>
        row.state === "not_connected" && (isAdmin || !connectNeedsAdmin(row.source)) ? (
          <Button
            variant="secondary"
            size="sm"
            onClick={(e) => {
              e.stopPropagation();
              navigate(connectHref(row.source));
            }}
            data-testid="ctem-path-source-row-connect"
          >
            {t_i18n("Connect")}
          </Button>
        ) : (
          <SourceStatus row={row} platformSources={platformSources} />
        ),
    },
    {
      key: "count_30d",
      header: "Signals (30 days)",
      align: "right",
      // Wide enough for the header and its sort mark in every locale (UX A3 of #2436, UX round 1 on #3974, B1).
      width: SOURCE_SHEET_COLUMN_WIDTH.count_30d,
      hideable: true,
      firstSort: "desc",
      sortValue: (row) => row.source.count_30d ?? 0,
      csv: (row) => row.source.count_30d ?? 0,
      // The compact count with its exact value on hover (#5233, UX round 1 on #5234, B1).
      cell: (row) => (
        <CompactFigure exact={exactCount(row.source.count_30d ?? 0)} testId="ctem-signal-path-settings-source-count">
          {formatCount(row.source.count_30d ?? 0)}
        </CompactFigure>
      ),
    },
    {
      key: "last_signal_at",
      header: "Last signal",
      hideable: true,
      hideBelow: "4xl",
      width: SOURCE_SHEET_COLUMN_WIDTH.last_signal_at,
      sortValue: (row) => row.source.last_signal_at ?? "",
      csv: (row) => row.source.last_signal_at ?? "",
      cell: (row) =>
        row.source.last_signal_at ? (
          <span className="tabular-nums">{formatShortDateTimeIntl(intl, row.source.last_signal_at)}</span>
        ) : (
          <span className="text-default-secondary">{t_i18n("None")}</span>
        ),
    },
  ];
  const filters: DataTableFilter<SourceTableRow>[] = [
    {
      key: "provider",
      label: "Provider",
      values: (row) => [row.source.provider],
      options: [...new Set(rows.map((r) => r.source.provider))].map((p) => ({ value: p, label: providerName(p) })),
    },
    {
      key: "status",
      label: "Status",
      values: (row) => [row.state],
      options: [...new Set(rows.map((r) => r.state))].map((s) => ({ value: s, label: t_i18n(stateLabel(s)) })),
    },
  ];
  const rowActions = (row: SourceTableRow) => {
    const hook = row.source.webhook_id ? webhookById.get(row.source.webhook_id) : undefined;
    return (
      <span className="inline-flex items-center gap-1">
        {hook && isAdmin && (
          <Switch
            checked={hook.enabled}
            disabled={updateHook.isPending}
            onCheckedChange={(on) => toggleHook(hook.id, on)}
            aria-label={hook.enabled ? t_i18n("Disable") : t_i18n("Enable")}
            data-testid="ctem-path-source-webhook-switch"
          />
        )}
        {hook && isAdmin && (
          <Tip content={t_i18n("Configure and test")}>
            <Button variant="ghost" size="sm" onClick={() => setHookDialog({ source: hook })} data-testid="ctem-path-source-webhook-configure">
              <Icon name="chevron-right" size={16} aria-hidden />
              <span className="sr-only">{t_i18n("Configure and test")}</span>
            </Button>
          </Tip>
        )}
        {!(hook && isAdmin) && (
          // A chevron says the row expands (#2736, Sam 28 Nov 2026): never a gear; the whole row toggles it too.
          <Tip content={opened.has(row.key) ? t_i18n("Close its settings") : t_i18n("Configure")}>
            <Button
              variant="ghost"
              size="sm"
              aria-expanded={opened.has(row.key)}
              onClick={() => setOpened((prev) => toggleSet(prev, row.key))}
              data-testid="ctem-path-source-configure"
            >
              <Icon name="chevron-down" size={16} className={cn("transition-transform", opened.has(row.key) && "rotate-180")} aria-hidden />
              <span className="sr-only">{t_i18n("Configure")}</span>
            </Button>
          </Tip>
        )}
      </span>
    );
  };

  return (
    <Card data-testid="ctem-path-sources" data-path={path.id}>
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
        <div className="flex min-w-0 flex-col gap-1">
          <CardTitle>{t_i18n("Path settings")}</CardTitle>
          <p className="content-compact text-default-secondary">
            {t_i18n("Every source that can feed this path: its intake, its run-as user, its webhooks and its schedule.")}
          </p>
          {/* What is missing, in a few words, and where to start (#2822). */}
          {(missing.length > 0 || (firstToFix && isAdmin)) && (
            <span className="flex flex-wrap items-center gap-2">
              {missing.length > 0 && (
                <span className="content-compact text-default-secondary" data-testid="ctem-path-sources-missing">
                  {missing.join(", ")}
                </span>
              )}
              {firstToFix && isAdmin && firstToFix.state === "no_organization" && (
                // The source is on (#7504): what is missing is an organization, not a setting of the source.
                <Button variant="link" size="sm" onClick={() => navigate(profileFieldHref("tracked_organizations"))} data-testid="ctem-path-sources-organizations">
                  {t_i18n("Open tracked organizations")}
                </Button>
              )}
              {firstToFix && isAdmin && firstToFix.state !== "no_organization" && (
                <Button variant="link" size="sm" onClick={() => setOpened((prev) => new Set([...prev, firstToFix.key]))} data-testid="ctem-path-sources-start">
                  {t_i18n("Start with {source}", { source: firstToFix.name })}
                </Button>
              )}
            </span>
          )}
        </div>
        {isAdmin && (
          <Tip content={t_i18n("A source of your own: any tool posts signed JSON to its own URL, mapped to this path.")}>
            {/* Default size, as the sibling card-header actions "Add integrations" and "Add paths" (B5 of UX round 1 on #4760). */}
            <Button variant="secondary" onClick={() => setHookDialog({ source: null })} data-testid="ctem-path-source-add-webhook">
              <Icon name="plus" size={16} aria-hidden />
              {t_i18n("Add a custom webhook source")}
            </Button>
          </Tip>
        )}
      </CardHeader>
      <CardContent className="@container">
        {!isAdmin && (
          <p className="pb-3 content-compact text-default-secondary" data-testid="ctem-path-sources-read-only">
            {t_i18n("Only an administrator can change the sources of a trigger path.")}
          </p>
        )}
        <div data-testid="ctem-path-sources-scroll">
              <DataTable
                rows={rows}
                columns={columns}
                rowKey={(row) => row.key}
                defaultSort={{ key: "status", direction: "asc" }}
                searchFields={(row) => [row.name, row.integration, sourceKindText(t_i18n, row.source)]}
                searchPlaceholder={t_i18n("Search the sources of this path")}
                filters={filters}
                defaultPageSize={10}
                compactSearch
                layout="fixed"
                rowTestId="ctem-path-source-row"
                rowDataAttributes={(row) => ({ "data-state": row.state, "data-provider": row.source.provider, "data-kind": row.source.kind })}
                rowActions={rowActions}
                rowActionsWidth={isAdmin ? 104 : 56}
                // Every row opens on a click anywhere (#2736): a webhook row its configure view, any other its settings in place.
                onRowClick={(row) => {
                  const hook = row.source.webhook_id ? webhookById.get(row.source.webhook_id) : undefined;
                  if (hook && isAdmin) setHookDialog({ source: hook });
                  else setOpened((prev) => toggleSet(prev, row.key));
                }}
                toggleInCell
                expandedRow={(row) =>
                  opened.has(row.key) ? (
                    <SourceConfig
                      path={path}
                      paths={paths}
                      source={row.source}
                      connected={connected}
                      labels={labels}
                      profile={profile}
                      isAdmin={isAdmin}
                      saving={save.isPending || sourceUse.isPending}
                      onSave={onSave}
                      onUse={onUse}
                      platformSources={platformSources}
                      onEnable={setEnabling}
                      // A path chip opens that path with the same source's row opened (#2784).
                      onOpenPath={
                        onOpenPath
                          ? (next) => {
                              setOpened(new Set([row.key]));
                              onOpenPath(next);
                            }
                          : undefined
                      }
                    />
                  ) : null
                }
                emptyLabel={t_i18n("Agents and the API record this path: it has no integration source.")}
                noResultsLabel={t_i18n("No source matches the search and filters.")}
              />
        </div>
      </CardContent>
      <WebhookSourceDialog
        open={hookDialog !== null}
        pathId={path.id}
        pathLabel={t_i18n(path.label)}
        source={hookDialog?.source ?? null}
        onClose={() => setHookDialog(null)}
      />
      <PlatformSourceEnableDialog
        source={enabling}
        label={enabling ? `${providerName(enabling.provider)} ${t_i18n(SOURCE_KIND_LABEL[enabling.kind])}` : ""}
        onClose={() => setEnabling(null)}
      />
    </Card>
  );
}
