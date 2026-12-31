// SPDX-License-Identifier: Apache-2.0

/**
 * The configuration of one source, drawn in its opened row of the path table (#2740, dev-docs/ctem-signals.md
 * section 2bis). One skeleton for every source kind, nothing lost from the former stacked lines:
 * - a header: what the source listens to and, for a source XTM One provisions, one muted line on what it provisions;
 * - Integrations: one aligned row per integration (state, run-as, Open in actions, labelled switch), the scheduled
 *   pass's runs-on, schedule and organization-wide switch, or Connect;
 * - PIRs, on the PIR playbook only;
 * - Objects in the platform, summarized by kind and collapsed past three, the fleets' objects apart;
 * - Paths: the paths it feeds as chips (this one marked) and "Use on this path" as a labelled switch.
 */
import type { ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { Chip, Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import type { CtemPlatformSource, CtemSignalPath, CtemSignalPathSource, CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { useGitHubWebhooksOf, useIntegrations } from "@/hooks/api/useIntegrationApi";
import type { OrganizationProfile } from "@/hooks/api/useOrganizationContextApi";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import {
  DEFAULT_ATTACK_SURFACE,
  DEFAULT_EVIDENCE_HEALTH,
  type EvidenceHealthPass,
  evidenceHealthRuns,
  evidenceHealthSavedIntegration,
} from "@/lib/organization-profile";
import { GENERIC_NOTICE_PREFIX, useNoticeDismissals } from "../notice-dismissal";
import { useConfirmPathsOff } from "./ConfirmPathsOffDialog";
import { SourceWebhookSetup, needsWebhookSetup } from "./SourceWebhookSetup";
import { GitHubWebhookTargets } from "./GitHubWebhookTargets";
import { SourceWebhookEvents } from "./SourceWebhookEvents";
import { EvidenceHealthRunAsRow } from "./EvidenceHealthRunAsRow";
import { LabelledSwitch } from "./LabelledSwitch";
import { PlatformSourceControls, PlatformSourceObjects } from "./PlatformSourceControls";
import { PLATFORM_NAME, integrationNamesById, isProvisioned, platformSourceFixRoute, sourceReasonLine } from "./platform-sources";
import { PirSelection } from "./PirSelection";
import { overlappingTargets } from "./source-integration-overlap";
import {
  canExclude,
  connectHref,
  connectNeedsAdmin,
  isWebhookListener,
  noDeliveryYet,
  passSourceIntegrationIds,
  passSourceRunsOn,
  pathsUsing,
  profilePassField,
  sourceKey,
  sourceReturnPath,
  sourceState,
  webhookIncomplete,
  withIntegrationUse,
} from "./signal-sources";

/**
 * The state of one integration feeding a webhook listener (#2736): Connected when a delivery from it is trusted (a
 * webhook secret is set), Waiting for webhook without the secret, Disconnected when the integration is not connected.
 * @i18n-keys
 */
const INTEGRATION_STATE_LABEL = { connected: "Connected", waiting: "Waiting for webhook", disconnected: "Disconnected" } as const;

function integrationState(i: CtemSourceIntegration): keyof typeof INTEGRATION_STATE_LABEL {
  if (i.status !== "connected") return "disconnected";
  return i.webhook_secret_set ? "connected" : "waiting";
}

/**
 * The integrations feeding a webhook listener, one aligned row each (#2736, Sam 28 Nov 2026): name, state, last
 * verified delivery and "Use on this source" (default on for every connected integration; off writes
 * `signal_sources.excluded_integrations`). The provider's OAuth default app reads under its own name.
 */
function SourceIntegrationRows({
  pathId,
  source,
  isAdmin,
  saving,
  onToggle,
}: {
  pathId: string;
  source: CtemSignalPathSource;
  isAdmin: boolean;
  saving: boolean;
  onToggle: (integration: CtemSourceIntegration, use: boolean) => void;
}) {
  const { t_i18n, intl } = useFormatter();
  const location = useLocation();
  const rows = source.integrations ?? [];
  // #3040: the organizations or repositories two GitHub integrations of this source both deliver from.
  const githubIds = source.provider === "github" ? rows.filter((i) => i.id !== "oauth_default" && i.status === "connected").map((i) => i.id) : [];
  const overlaps = overlappingTargets(useGitHubWebhooksOf(isAdmin && githubIds.length > 1 ? githubIds : []));
  // Back to this source once the integration is created (UX round 1 on #3041, B1): the panel and this row open again.
  const addHref = `${connectHref(source)}&return=${encodeURIComponent(sourceReturnPath(location.pathname, location.search, pathId, sourceKey(source)))}`;
  // One grid for the whole list (UX round 1 on #2796, B2): every row shares the columns, a row without a switch included;
  // the delivery column holds its dated line on one line (B3). The name keeps an 8rem floor and the other columns size to
  // their content, so the name stays readable at 1080 in every locale (UX round 2 on #2796, B1).
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
    <ul
      // Each integration is its own block (UX round 1 on #3041, B2): a top border between blocks and more space around it
      // than inside it, so a block's notes and targets read as its own and never as the next one's.
      className="grid min-w-0 grid-cols-[minmax(8rem,1fr)_auto_auto_auto] gap-x-3"
      data-testid="ctem-path-source-integration-rows"
    >
      {rows.map((i) => {
        const state = integrationState(i);
        const name = i.id === "oauth_default" ? t_i18n("OAuth default app") : i.name;
        return (
          <li
            key={i.id}
            className="col-span-4 grid grid-cols-subgrid gap-y-1.5 border-t border-elevation-subtle-soft py-2 first:border-t-0 first:pt-0 last:pb-0"
            data-testid="ctem-path-source-integration-block"
            data-integration={i.id}
          >
          <div
            // One centre line for every cell of the row, the name included (#2822): each cell is a flex box of one height.
            className="col-span-4 grid min-h-8 grid-cols-subgrid items-center [&>*]:flex [&>*]:min-h-8 [&>*]:items-center"
            data-testid="ctem-path-source-integration-row"
            data-integration={i.id}
            data-state={state}
          >
            <Tip content={name}>
              <span className="min-w-0 font-medium" data-testid="ctem-path-source-integration-name">
                <span className="min-w-0 truncate">{name}</span>
              </span>
            </Tip>
            <span className={cn("min-w-0 break-words", state !== "connected" && "text-default-secondary")} data-testid="ctem-path-source-integration-state">
              {t_i18n(INTEGRATION_STATE_LABEL[state])}
            </span>
            <span className="min-w-0 truncate whitespace-nowrap text-default-secondary" data-testid="ctem-path-source-integration-delivery">
              {t_i18n("Last delivery: {date}", { date: i.last_delivery_at ? formatShortDateTimeIntl(intl, i.last_delivery_at) : t_i18n("Never") })}
            </span>
            {state === "disconnected" ? (
              <span aria-hidden />
            ) : (
              <LabelledSwitch
                label={t_i18n("Use on this source")}
                ariaLabel={`${t_i18n("Use on this source")}: ${name}`}
                checked={i.used}
                disabled={!isAdmin || saving}
                onCheckedChange={(use) => onToggle(i, use)}
                testId="ctem-path-source-integration-use"
              />
            )}
          </div>
          {/* An overlap is about this integration: its note sits right under its own header row (UX round 1 on #3041, B2). */}
          {(overlaps[i.id] ?? []).length > 0 && (
            <span className="col-span-4 flex min-w-0 items-start gap-1.5 text-default-secondary" role="note" data-testid="ctem-path-source-integration-overlap">
              <Icon name="info" size={16} aria-hidden className="mt-0.5 shrink-0" />
              <span className="min-w-0">
                {t_i18n("Another integration of this source also receives {targets}: each alert is recorded once, but one of the two webhooks can be removed.", {
                  targets: (overlaps[i.id] ?? []).join(", "),
                })}
              </span>
            </span>
          )}
          {/* What it does not send or could not read for this source (#6860), whatever else it delivers. */}
          {i.used && state !== "disconnected" && (
            <div className="col-span-4 empty:hidden">
              <SourceWebhookEvents source={source} integration={i} isAdmin={isAdmin} />
            </div>
          )}
          {/* Its one next step, on its own row, full width (#2822): never a status alone. */}
          {needsWebhookSetup(i) && (
            <div className="col-span-4">
              <SourceWebhookSetup source={source} integration={i} isAdmin={isAdmin} />
            </div>
          )}
          {/* Every GitHub webhook of the integration, one per organization or repository, stays listed and editable
              after the first delivery (#2962). */}
          {isAdmin && source.provider === "github" && i.id !== "oauth_default" && state !== "disconnected" && (
            <div className="col-span-4">
              <GitHubWebhookTargets integration={i} events={source.provider_webhook_events ?? []} firstSetupOpen={needsWebhookSetup(i)} />
            </div>
          )}
          </li>
        );
      })}
    </ul>
    {/* #3040: a source takes several integrations of its provider, one per organization or token; each feeds it on its own. */}
    {isAdmin && (
      <span>
        <Button asChild variant="secondary" size="sm">
          <Link to={addHref} data-testid="ctem-path-source-integration-add">
            <Icon name="plus" size={16} aria-hidden />
            {t_i18n("Add an integration")}
          </Link>
        </Button>
      </span>
    )}
    </div>
  );
}

/** One titled section of the panel: a label column on the left, its content on the right, on one grid. */
function ConfigSection({ title, testId, children }: { title: string; testId: string; children: ReactNode }) {
  return (
    <section
      className="grid grid-cols-[minmax(0,9rem)_minmax(0,1fr)] gap-x-4 border-t border-elevation-subtle-soft py-2.5 content-compact"
      data-testid={testId}
      aria-label={title}
    >
      {/* The title sits on the centre line of the section's first row (#2822): rows are 2rem high, and self-start keeps
          the title 2rem high instead of stretching it to the whole section. */}
      <h3 className="flex min-h-8 items-center self-start font-medium">{title}</h3>
      <div className="flex min-w-0 flex-col gap-1.5">{children}</div>
    </section>
  );
}

function ownLines(source: CtemSignalPathSource, platform: readonly CtemPlatformSource[]): CtemPlatformSource[] {
  return platform.filter((s) => s.provider === source.provider && s.kind === source.kind);
}

/** An error its reader cannot fix, a failed read (#7331) or refused calls (#7523): an administrator does. */
function asksAdministrator(error: NonNullable<CtemSignalPathSource["errors"]>[number]): boolean {
  return error.reason_code === "read_failed_ask" || error.reason_code === "read_failed_untold" || error.reason_code === "calls_refused_ask";
}

/**
 * The fix of each integration in error (UX round 1 on #2653, B2): a real action, the page where it is done; a fix
 * done on this page (its switch, Set up) is the row's own control and gets no link. A failed read an administrator
 * fixes (#7331) says so, with no link.
 */
function SourceFixLinks({ source, platformSources }: { source: CtemSignalPathSource; platformSources: readonly CtemPlatformSource[] }) {
  const { t_i18n, intl } = useFormatter();
  const formatTime = (iso: string) => formatShortDateTimeIntl(intl, iso);
  const names = integrationNamesById(source, ownLines(source, platformSources));
  const fixes = (source.errors ?? [])
    .map((e) => ({ e, route: platformSourceFixRoute(e) }))
    .filter((f) => Boolean(f.route) || asksAdministrator(f.e));
  if (fixes.length === 0) return null;
  return (
    <ul className="flex flex-col gap-1" data-testid="ctem-path-source-fixes">
      {fixes.map(({ e, route }) => (
        <li key={e.integration_id} className="flex min-w-0 items-center gap-2">
          <span className="min-w-0 text-default-secondary">{sourceReasonLine(e, names.get(e.integration_id), t_i18n, null, formatTime)}</span>
          {route && (
            <Button asChild variant="secondary" size="sm" className="shrink-0">
              <Link to={route} data-testid="ctem-path-source-fix">
                {t_i18n("Fix it")}
              </Link>
            </Button>
          )}
        </li>
      ))}
    </ul>
  );
}

/**
 * The paths one switch of the source feeds, as chips, this path marked first (#2740). A chip carries its path label
 * alone and sizes to it (UX round 1 B1: never a cut chip); the current path is marked by the info tone and a leading
 * check, with aria-current and a screen-reader "This path". Every other chip opens its path with this source's row
 * opened (#2784), a button with its "Open <path>" tip, so no chip reads as a dead control.
 */
function FeedChips({
  pathId,
  feeds,
  onOpenPath,
}: {
  pathId: string;
  feeds: readonly { path: string; label: string }[];
  onOpenPath?: (pathId: string) => void;
}) {
  const { t_i18n } = useFormatter();
  const ordered = [...feeds].sort((a, b) => Number(b.path === pathId) - Number(a.path === pathId));
  return (
    <span className="flex min-h-8 min-w-0 flex-wrap items-center gap-1.5" data-testid="ctem-path-source-feeds">
      {ordered.map((f) => {
        const current = f.path === pathId;
        if (!current && onOpenPath) {
          const open = t_i18n("Open {path}", { path: f.label });
          return (
            <Tip key={f.path} content={open}>
              <button
                type="button"
                className="inline-flex shrink-0 cursor-pointer items-center rounded-sm outline-none hover:opacity-80 focus-visible:ring-2 focus-visible:ring-focus"
                onClick={() => onOpenPath(f.path)}
                aria-label={open}
                data-testid="ctem-path-source-feed"
                data-current={false}
                data-path={f.path}
              >
                <Chip label={f.label} severity="neutral" className="shrink-0 cursor-pointer whitespace-nowrap" />
              </button>
            </Tip>
          );
        }
        return (
          <span
            key={f.path}
            className="inline-flex shrink-0 items-center gap-1"
            data-testid="ctem-path-source-feed"
            data-current={current}
            data-path={f.path}
            aria-current={current ? "true" : undefined}
          >
            {current && <Icon name="check" size={16} className="text-feedback-info-primary" aria-hidden />}
            {/* The full label in the tooltip when the chip is cut (#2822). */}
            <Tip content={f.label}>
              <span className="inline-flex min-w-0">
                <Chip label={f.label} severity={current ? "info" : "neutral"} className="shrink-0 whitespace-nowrap" />
              </span>
            </Tip>
            {current && <span className="sr-only">{t_i18n("This path")}</span>}
          </span>
        );
      })}
    </span>
  );
}

export function SourceConfig({
  path,
  paths,
  source,
  connected,
  labels,
  profile,
  isAdmin,
  saving,
  onSave,
  onUse,
  platformSources,
  onEnable,
  onOpenPath,
}: {
  path: CtemSignalPath;
  /** Every trigger path: which of them use the source now (#6998). */
  paths: readonly CtemSignalPath[];
  source: CtemSignalPathSource;
  connected: ReadonlySet<string>;
  labels: Record<string, string>;
  profile: OrganizationProfile | undefined;
  isAdmin: boolean;
  saving: boolean;
  onSave: (next: Partial<OrganizationProfile>, done: string) => void;
  /** Uses this source on the path, or takes it off (#6987). */
  onUse: (sourceKey: string, use: boolean) => void;
  platformSources: readonly CtemPlatformSource[];
  onEnable: (source: CtemPlatformSource) => void;
  /** Opens another path of the panel with this source's row opened (#2784). */
  onOpenPath?: (pathId: string) => void;
}) {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const [confirmOff, guardOff] = useConfirmPathsOff();
  const { data: integrations = [] } = useIntegrations();
  const state = sourceState(source, connected);
  const passField = profilePassField(source);
  const key = sourceKey(source);
  const provisioned = isProvisioned(source);
  const own = ownLines(source, platformSources);
  // "Set up" opens the enable dialog of the first integration of the provider still off (#2434).
  const firstOff = own.find((s) => !s.enabled && s.integration_connected);

  const attackSurface = { ...DEFAULT_ATTACK_SURFACE, ...(profile?.attack_surface ?? {}) };
  const evidenceHealth: EvidenceHealthPass = { ...DEFAULT_EVIDENCE_HEALTH, ...((profile?.evidence_health ?? {}) as Partial<EvidenceHealthPass>) };
  const opencrqIds = integrations.filter((i) => i.provider === source.provider && i.status === "connected").map((i) => i.id);
  // The integration the evidence health pass reads, as `resolve_pass` picks it: the declared one, else the single connected one (#1937).
  const evidenceRuns = evidenceHealthRuns(evidenceHealth, opencrqIds).integration || evidenceHealth.integration.trim();
  // The attack surface switch is the stored flag; the evidence health pass may run unset (#1344): the API's truth.
  const passOn = passField === "attack_surface" ? attackSurface.enabled : Boolean(source.available);
  // One resolver with the table's Integrations column (#3934): the column and Runs on name the same integrations.
  const passIds = passSourceIntegrationIds(source, profile, integrations);
  const cadence = passField === "attack_surface" ? attackSurface.cadence_hours : passField === "evidence_health" ? evidenceHealth.cadence_hours : null;
  const runsOn = passSourceRunsOn(source, profile, integrations);
  // The outside lens "no scope" line: an administrator may close it (#5043), stored with the other closed notices.
  const { dismissed, dismiss } = useNoticeDismissals();
  const noScopeKey = `${GENERIC_NOTICE_PREFIX}ctem-path-source-no-scope`;
  const noScope =
    passField === "attack_surface" && !(profile?.owned_domains?.length || profile?.address_ranges?.length) && !(isAdmin && dismissed?.includes(noScopeKey));
  // A pass switch needs the integration it runs on: chosen on its card, or the single connected one; without one it points there.
  const switchable = (passField === "evidence_health" || passField === "attack_surface") && passIds.length > 0;

  // The paths one switch stops: a provisioned source's own feeds, a pass's path and the paths it also feeds (#2740).
  const fromLines = own.flatMap((s) => s.feeds ?? []);
  const feeds = [
    ...new Map(
      (fromLines.length > 0 ? fromLines : [{ path: path.id, label: labels[path.id] ?? path.label }, ...(source.also_feeds ?? []).map((id) => ({ path: id, label: id }))]).map(
        (f) => [f.path, { path: f.path, label: labels[f.path] ?? t_i18n(f.label) }],
      ),
    ).values(),
  ];
  const using = pathsUsing(paths, key);
  const others = feeds.filter((f) => f.path !== path.id && using.has(f.path)).map((f) => f.label);
  const platform = PLATFORM_NAME[source.provider] ?? source.provider;
  const showObjects = provisioned && state !== "not_connected" && own.some((s) => (s.objects ?? []).length > 0 || (s.fleet_objects ?? []).length > 0);
  const showPaths = feeds.length > 1 || canExclude(source);
  // A section renders only with content (UX round 1 B2): a source XTM One runs itself (the inventory pass) has no
  // integration row, so it gets no empty Integrations title.
  const webhookListener = isWebhookListener(source) && (source.integrations ?? []).length > 0;
  // #7331: a source read by a sync has no control here, but its failed read has its reason and its fix.
  const hasFix = state === "error" && (source.errors ?? []).some((e) => platformSourceFixRoute(e) !== null || asksAdministrator(e));
  const showIntegrations = provisioned || Boolean(passField) || state === "not_connected" || webhookListener || hasFix;
  const toggleIntegration = (integration: CtemSourceIntegration, use: boolean) =>
    onSave(
      { signal_sources: withIntegrationUse(profile?.signal_sources, key, integration.id, use) },
      use ? t_i18n("Integration used on this source") : t_i18n("Integration taken off this source"),
    );

  // An off of the organization-wide pass stops every path it feeds: asked first when they are several (#2784).
  const togglePass = (enabled: boolean) => {
    if (!enabled) return guardOff(feeds.map((f) => f.label), t_i18n("Turn off the scheduled pass?"), () => savePass(false));
    savePass(true);
  };
  const savePass = (enabled: boolean) => {
    if (passField === "attack_surface") onSave({ attack_surface: { ...attackSurface, enabled } }, t_i18n("Scheduled pass saved"));
    // An off names the integration it ran on, as the Settings card does: `enabled: false` with none declared is the
    // legacy stored default, which `resolve_pass` reads as on, so the off would not hold (#1937).
    else if (passField === "evidence_health")
      onSave(
        { evidence_health: { ...evidenceHealth, enabled, integration: evidenceHealthSavedIntegration(evidenceHealth.integration.trim(), enabled, opencrqIds) } },
        t_i18n("Scheduled pass saved"),
      );
  };

  // The row's header (name, kind, state, counts) is the table's: this is the source's configuration, its opened row.
  return (
    <div className="flex flex-col" data-testid="ctem-path-source" data-provider={source.provider} data-kind={source.kind} data-state={state}>
      <div className="flex flex-col gap-0.5 pb-2.5 content-compact" data-testid="ctem-path-source-header">
        {/* The event is on the row already (#2822): a webhook listener's header says what it does now, in its state's words. */}
        {source.event && !webhookListener && <p>{t_i18n(source.event)}</p>}
        {/* With no integration connected, the section below says so: no second line (#6998). */}
        {/* In error, its reason and its fix say what happens (SourceFixLinks): never "Off" beside them (#7523). */}
        {webhookListener && state !== "not_connected" && state !== "error" && (
          <p className="text-default-secondary" data-testid="ctem-path-source-honest-state">
            {state === "excluded"
              ? t_i18n("Not used on this path: it records nothing here.")
              : state === "waiting"
                ? t_i18n("It records nothing until a signed webhook from one of its integrations reaches XTM One.")
                : state === "bound" && noDeliveryYet(source)
                  ? t_i18n("On, but no delivery has reached XTM One yet.")
                  : state === "bound" && webhookIncomplete(source)
                    ? t_i18n("On, but a webhook of its integrations does not send the event it reads.")
                    : state === "bound"
                      ? t_i18n("Each delivery from its integrations is recorded as it arrives.")
                      : t_i18n("Off: no integration is used on it.")}
          </p>
        )}
        {provisioned && state !== "not_connected" && (
          <p className="text-default-secondary">
            {t_i18n("XTM One provisions this source in its platform when you turn it on, as the run-as user you pick. Fleets and agents never turn it off.")}
          </p>
        )}
        {source.kind === "listener" && !provisioned && !webhookListener && state !== "not_connected" && (
          <p className="text-default-secondary">{t_i18n("A live listener runs while its integration is connected.")}</p>
        )}
      </div>

      {showIntegrations && (
      <ConfigSection title={t_i18n("Integrations")} testId="ctem-path-source-integrations">
        {state === "error" && <SourceFixLinks source={source} platformSources={platformSources} />}
        {webhookListener && state !== "not_connected" && (
          <SourceIntegrationRows pathId={path.id} source={source} isAdmin={isAdmin} saving={saving} onToggle={toggleIntegration} />
        )}
        {provisioned && state !== "not_connected" && (
          <PlatformSourceControls source={source} platformSources={platformSources} isAdmin={isAdmin} onEnable={onEnable} />
        )}
        {provisioned && (state === "not_set_up" || state === "error") && isAdmin && firstOff && (
          <span>
            <Button variant="secondary" size="sm" onClick={() => onEnable(firstOff)} data-testid="ctem-path-source-set-up">
              {t_i18n("Set up")}
            </Button>
          </span>
        )}
        {passField && state !== "not_connected" && (
          <>
            <LabelledSwitch
              label={t_i18n("Scheduled pass on")}
              note={feeds.length > 1 ? t_i18n("The switch is organization-wide.") : undefined}
              checked={passOn}
              disabled={!isAdmin || !switchable || saving}
              onCheckedChange={togglePass}
              testId="ctem-path-source-pass"
            />
            <dl className="grid grid-cols-[minmax(0,8rem)_minmax(0,1fr)] items-center gap-x-3 gap-y-1">
              <dt className="text-default-secondary">{t_i18n("Runs on")}</dt>
              <dd className="min-w-0 truncate" data-testid="ctem-path-source-runs-on">
                {runsOn.length ? runsOn.join(", ") : t_i18n("None")}
              </dd>
              {cadence != null && (
                <>
                  <dt className="text-default-secondary">{t_i18n("Schedule")}</dt>
                  <dd data-testid="ctem-path-source-schedule">{t_i18n("Every {count, plural, one {# hour} other {# hours}}", { count: cadence })}</dd>
                </>
              )}
              {/* #2739: who the evidence health pass reads OpenCRQ as, a row of this grid (UX round 4 on #2743, B1). */}
              {passField === "evidence_health" && (
                <EvidenceHealthRunAsRow
                  pass={evidenceHealth}
                  integration={integrations.find((i) => i.id === evidenceRuns)}
                  isAdmin={isAdmin}
                  saving={saving}
                  onSave={onSave}
                />
              )}
            </dl>
            {(!switchable || noScope) && (
              <span className="flex items-center gap-1.5 text-default-secondary" data-testid="ctem-path-source-missing">
                <Icon name="info" size={16} aria-hidden />
                {!switchable ? t_i18n("Choose the integration it runs on in its settings card.") : t_i18n("No owned domain or address range is set: the pass has nothing to look up.")}
                {switchable && isAdmin && (
                  <Tip content={t_i18n("Dismiss")}>
                    <Button variant="ghost" size="icon" className="h-7 w-7 shrink-0" aria-label={t_i18n("Dismiss")} onClick={() => dismiss([noScopeKey])} data-testid="ctem-path-source-no-scope-dismiss">
                      <Icon name="x" size={16} className="h-3.5 w-3.5" aria-hidden />
                    </Button>
                  </Tip>
                )}
              </span>
            )}
            {isAdmin && (
              <span>
                <Button variant="secondary" size="sm" onClick={() => navigate(connectHref(source))} data-testid="ctem-path-source-settings">
                  <Icon name="settings" size={16} aria-hidden />
                  {t_i18n("Open its settings")}
                </Button>
              </span>
            )}
          </>
        )}
        {state === "not_connected" && (
          <span className="text-default-secondary" data-testid="ctem-path-source-not-connected">
            {t_i18n("No integration of this provider is connected.")}
          </span>
        )}
        {/* A profile pass or the PIR playbook is connected from the organization profile: no Connect for a reader (UX r1 #1461 B1). */}
        {state === "not_connected" && (isAdmin || !connectNeedsAdmin(source)) && (
          <span>
            <Button variant="secondary" size="sm" onClick={() => navigate(connectHref(source))} data-testid="ctem-path-source-connect">
              {t_i18n("Connect")}
            </Button>
          </span>
        )}
      </ConfigSection>
      )}

      {source.kind === "pir_playbook" && state !== "not_connected" && (
        <ConfigSection title={t_i18n("PIRs")} testId="ctem-path-source-pir-section">
          <PirSelection path={path} profile={profile} isAdmin={isAdmin} saving={saving} onSave={onSave} />
        </ConfigSection>
      )}

      {showObjects && (
        <ConfigSection title={t_i18n("Objects in {platform}", { platform })} testId="ctem-path-source-objects">
          <PlatformSourceObjects source={source} platformSources={platformSources} />
        </ConfigSection>
      )}

      {showPaths && (
        <ConfigSection title={t_i18n("Paths")} testId="ctem-path-source-paths">
          {feeds.length > 1 && (
            <span className="flex min-w-0 flex-col gap-1" data-testid="ctem-path-source-shared">
              <FeedChips pathId={path.id} feeds={feeds} onOpenPath={onOpenPath} />
              {/* One plain line: when the path switch shows, its note already names the other paths using the source. */}
              {(provisioned || passField || !canExclude(source)) && (
                <span className="text-default-secondary">
                  {provisioned
                    ? t_i18n("Turning off Provisioned stops all of them.")
                    : passField
                      ? t_i18n("Turning off the scheduled pass stops all of them.")
                      : t_i18n("It can feed each of these paths.")}
                </span>
              )}
            </span>
          )}
          {canExclude(source) && (
            // One path alone: "Use on this path" never asks (#2784).
            <LabelledSwitch
              label={t_i18n("Use on this path")}
              // The paths that use it now, never the ones it could feed (#6998).
              note={others.length > 0 ? t_i18n("Other paths using it: {paths}.", { paths: others.join(", ") }) : t_i18n("No other path uses it.")}
              checked={!source.excluded}
              disabled={!isAdmin || saving}
              onCheckedChange={(use) => onUse(key, use)}
              testId="ctem-path-source-use"
            />
          )}
        </ConfigSection>
      )}
      {confirmOff}
    </div>
  );
}
