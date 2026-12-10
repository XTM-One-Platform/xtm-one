// SPDX-License-Identifier: Apache-2.0

/**
 * The Enterprise Edition card of Administration > Filigran Experience (#3595):
 * the edition of this platform, the state of its license, and the next step,
 * in the design of the OpenCTI and OpenAEV Filigran Experience page (a hero
 * card: icon, overline and title, a status tag, the body, the actions at the
 * foot).
 *
 * It says only what the platform already serves (`lib/enterprise-edition.ts`):
 * Community Edition is the backend's `edition`, never the absence of an
 * uploaded license, and a license start date or the reason a stored license
 * was refused are not shown because XTM One does not expose them. The
 * install, update and remove flow is the one of Settings > Platform
 * (`license-flow.tsx`), whose card is unchanged. Copilot mode has no edition:
 * the card renders nothing (the route is XTM One only).
 */

import { useId, type ReactNode } from "react";
import { Alert, Hero, HeroBody, HeroHeader, Icon, Link, Paper, Separator, Text, Thumbnail, Chip } from "@filigran/design-system";
import type { IconName } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EnterpriseCtaButtons } from "@/components/ui/enterprise-upsell";
import { usePlatformSettings } from "@/hooks/api/useAiAdoptionApi";
import { usePlatformRegistrations } from "@/hooks/api/usePlatformApi";
import { useEdition, usePlatformConfig, useXTMLicense, useAgenticSource } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { FILIGRAN_CONTACT_URL } from "@/lib/constants";
import {
  connectedPlatforms,
  enterpriseEditionState,
  type ConnectedPlatform,
  type EnterpriseEditionSource,
  type EnterpriseEditionState,
} from "@/lib/enterprise-edition";
import { formatDate } from "@/lib/utils";
import { useLicenseFlow } from "./license-flow";

/** What Enterprise Edition unlocks, as the Community Edition body lists it (dev-docs/reference/editions.md). @i18n-keys */
const CAPABILITY_LABELS = {
  agents: "Agents and chat",
  assignments: "Assignments and automations",
  knowledge: "Knowledge bases",
  identity: "Single sign-on, SCIM and login history",
} as const;

const CAPABILITY_ICONS = {
  agents: "bot",
  assignments: "workflow",
  knowledge: "book-text",
  identity: "shield-check",
} as const satisfies Record<keyof typeof CAPABILITY_LABELS, IconName>;

/** Where the Enterprise Edition comes from. @i18n-keys */
const SOURCE_LABELS = {
  env_var: "Environment variable",
  database: "Database",
  ee_platform: "Connected Enterprise Edition platform",
} as const satisfies Record<EnterpriseEditionSource, string>;

function DetailRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 border-b border-elevation-subtle-soft pb-2 last:border-b-0 last:pb-0">
      <dt className="content-compact text-default-secondary">{label}</dt>
      <dd className="m-0 flex min-w-0 flex-wrap items-center justify-end gap-1.5 text-right">{children}</dd>
    </div>
  );
}

/** The platforms connected to XTM One, XTM Hub left out: nothing at all while none is registered. */
function ConnectedPlatformsRow({ platforms }: { platforms: ConnectedPlatform[] }) {
  const { t_i18n } = useFormatter();
  if (platforms.length === 0) return null;
  return (
    <DetailRow label={t_i18n("Connected platforms")}>
      {platforms.map((platform) => (
        <span key={platform.id} className="inline-flex items-center gap-1">
          <Badge variant={platform.healthy ? "success" : "warning"}>{platform.title}</Badge>
          {platform.enterprise && <Chip severity="ee" size="sm" label="EE" aria-label={t_i18n("Enterprise Edition")} />}
        </span>
      ))}
    </DetailRow>
  );
}

export function EnterpriseEditionCard({ "data-testid": testId }: { "data-testid"?: string }) {
  const { t_i18n } = useFormatter();
  const titleId = useId();
  const edition = useEdition();
  const license = useXTMLicense();
  const config = usePlatformConfig();
  const agenticSource = useAgenticSource();
  const { data: settings } = usePlatformSettings();
  const { data: registrations } = usePlatformRegistrations();
  const platforms = connectedPlatforms(registrations);
  const hasDbLicense = settings?.has_db_license ?? false;
  const hasEnvLicense = settings?.has_env_license ?? false;
  const { openInstall, removeLicense, pending, LicenseDialogs } = useLicenseFlow({
    hasLicense: license?.valid === true,
    hasEnvLicense,
  });

  // Editions are an XTM One concept: Copilot mode has none, so there is no card.
  if (edition === "") return null;

  const state = enterpriseEditionState({ edition, license, agenticSource, hasDbLicense, hasEnvLicense });
  const isEnterprise = state.kind === "enterprise_license" || state.kind === "ee_platform";
  const contactLink = (
    <Link href={FILIGRAN_CONTACT_URL} external externalLabel={t_i18n("(opens in a new tab)")}>
      {t_i18n("Contact Filigran")}
    </Link>
  );
  const envCode = <code className="text-feedback-warning-primary">ENTERPRISE_LICENSE</code>;
  // The dates read like the status: green while the license is in force, amber when it needs renewing, red once it is not active.
  const dateTone = state.health === "active" ? "success" : state.health === "not_active" ? "destructive" : "warning";
  const notActive = state.health === "not_active" && (state.storedButInactive || state.kind === "enterprise_license");

  return (
    <>
      <Hero className="h-full" role="region" aria-labelledby={titleId} data-testid={testId}>
        <HeroHeader
          icon={
            <Thumbnail elevation={2}>
              <Icon name="rocket" size={24} className="text-accent" />
            </Thumbnail>
          }
          action={<StatusTag state={state} />}
        >
          <Text as="span" variant="content-compact" className="m-0 uppercase tracking-wider text-accent">
            {t_i18n("Filigran Experience")}
          </Text>
          <div className="flex flex-wrap items-center gap-2">
            <Text as="h2" id={titleId} variant="title-md" className="m-0">
              {t_i18n("Enterprise Edition")}
            </Text>
            {isEnterprise && <Chip severity="ee" size="sm" label="EE" aria-hidden />}
          </div>
        </HeroHeader>

        <HeroBody className="flex-1 flex-col items-stretch">
          {state.kind === "community" && (
            <>
              <Text as="p" variant="title-xs" className="m-0">
                {t_i18n("Unlock agents, automations and more with Enterprise Edition")}
              </Text>
              <Text as="p" variant="content-base" className="m-0 text-default-secondary">
                {t_i18n("Everything is already installed. Connect an Enterprise Edition OpenCTI, OpenAEV or OpenCRQ platform, or install a Filigran license, to unlock agents, chat and automations - no redeploy.")}{" "}
                {contactLink}
              </Text>
              <ul className="m-0 grid list-none grid-cols-1 gap-2 p-0 sm:grid-cols-2">
                {(Object.keys(CAPABILITY_LABELS) as Array<keyof typeof CAPABILITY_LABELS>).map((key) => (
                  <li key={key} className="min-w-0">
                    <Paper elevation={2} padding={8} className="flex h-full items-center gap-2">
                      <span className="flex size-8 shrink-0 items-center justify-center rounded-sm bg-accent/10 text-accent">
                        <Icon name={CAPABILITY_ICONS[key]} size={16} />
                      </span>
                      <Text as="span" variant="content-compact" className="min-w-0">
                        {t_i18n(CAPABILITY_LABELS[key])}
                      </Text>
                    </Paper>
                  </li>
                ))}
              </ul>
            </>
          )}

          {state.kind === "ee_platform" && (
            <>
              <dl className="m-0 flex flex-col gap-2">
                <DetailRow label={t_i18n("Edition")}>
                  <Badge variant="outline">{t_i18n("Enterprise Edition")}</Badge>
                </DetailRow>
                <DetailRow label={t_i18n("Source")}>
                  <Badge variant="outline">{t_i18n(SOURCE_LABELS.ee_platform)}</Badge>
                </DetailRow>
                <ConnectedPlatformsRow platforms={platforms} />
              </dl>
              <Text as="p" variant="content-base" className="m-0 text-default-secondary">
                {t_i18n("Enterprise Edition is active through your connected Enterprise Edition platform: every capability is on, under the included agentic allowance ({daily} per day, {monthly} per month, {yearly} per year, shared across the deployment).", {
                  daily: config?.agentic_quotas.daily ?? 0,
                  monthly: config?.agentic_quotas.monthly ?? 0,
                  yearly: config?.agentic_quotas.yearly ?? 0,
                })}
              </Text>
              <Text as="p" variant="content-base" className="m-0 text-default-secondary">
                {t_i18n("Install a Filigran license to carry your own agentic capacity, sized to your usage.")}
              </Text>
            </>
          )}

          {state.kind === "enterprise_license" && license && (
            <dl className="m-0 flex flex-col gap-2">
              {state.source && (
                <DetailRow label={t_i18n("Source")}>
                  <Badge variant="outline">{t_i18n(SOURCE_LABELS[state.source])}</Badge>
                </DetailRow>
              )}
              {license.customer && (
                <DetailRow label={t_i18n("Organization")}>
                  <Badge variant="outline">{license.customer}</Badge>
                </DetailRow>
              )}
              <DetailRow label={t_i18n("Scope")}>
                <Badge variant="outline">{license.license_global ? t_i18n("Global") : t_i18n("Current instance")}</Badge>
              </DetailRow>
              {license.start && (
                <DetailRow label={t_i18n("Start date")}>
                  <Badge variant={dateTone}>{formatDate(license.start)}</Badge>
                </DetailRow>
              )}
              {license.expiration && (
                <DetailRow label={t_i18n("Expires")}>
                  <Badge variant={dateTone}>{formatDate(license.expiration)}</Badge>
                </DetailRow>
              )}
              {license.license_type && (
                <DetailRow label={t_i18n("Type")}>
                  <Badge variant="outline" className="capitalize">{license.license_type}</Badge>
                </DetailRow>
              )}
              <ConnectedPlatformsRow platforms={platforms} />
            </dl>
          )}

          {state.health === "expiring" && (
            <Alert
              severity="warning"
              title={t_i18n("License expires within 3 months")}
              description={<>{t_i18n("Renew your license with Filigran before it expires, so Enterprise Edition stays active.")} {contactLink}</>}
            />
          )}
          {state.health === "grace" && (
            <Alert
              severity="warning"
              title={t_i18n("This license has expired. Enterprise Edition stays active for {days, plural, one {# more day} other {# more days}}.", { days: state.graceDays })}
              description={<>{t_i18n("Renew your license with Filigran before the grace period ends.")} {contactLink}</>}
            />
          )}
          {notActive && (
            <Alert
              severity="error"
              title={t_i18n("The license of this platform is not active")}
              description={<>{t_i18n("A stored license can be expired, invalid or issued for another platform. Install a valid license, or contact Filigran.")} {contactLink}</>}
            />
          )}
          {state.kind === "ee_platform" && state.storedButInactive && (
            <Alert
              severity="warning"
              title={t_i18n("The stored license is not active")}
              description={<>{t_i18n("Enterprise Edition stays on through your connected platform. Install a valid license to carry your own agentic capacity.")} {contactLink}</>}
            />
          )}
          {state.source === "env_var" && state.kind === "enterprise_license" && (
            <Alert
              severity="info"
              title={t_i18n("Environment variable override active")}
              description={<>{t_i18n("The")} {envCode} {t_i18n("environment variable takes priority over any license stored in the database. To manage the license from this UI, remove the environment variable and restart.")}</>}
            />
          )}
          {state.envFailed && (
            <Alert
              severity="warning"
              title={<>{t_i18n("An")} {envCode} {t_i18n("environment variable is set but the license failed validation. Check that it contains a valid PEM certificate.")}</>}
            />
          )}

          <Footer
            state={state}
            hasDbLicense={hasDbLicense}
            hasLicense={license?.valid === true}
            pending={pending}
            onInstall={openInstall}
            onRemove={removeLicense}
          />
        </HeroBody>
      </Hero>
      {LicenseDialogs}
    </>
  );
}

/** The status tag of the header: by text, never by colour alone. */
function StatusTag({ state }: { state: EnterpriseEditionState }) {
  const { t_i18n } = useFormatter();
  if (state.kind === "community" && !state.storedButInactive && !state.envFailed) {
    return <Badge variant="outline">{t_i18n("Community Edition")}</Badge>;
  }
  if (state.kind === "community" || state.health === "not_active") {
    return <Badge variant="destructive">{t_i18n("Not active")}</Badge>;
  }
  if (state.health === "expiring") return <Badge variant="warning">{t_i18n("Expiring soon")}</Badge>;
  if (state.health === "grace") return <Badge variant="warning">{t_i18n("Grace period")}</Badge>;
  return <Badge variant="success">{t_i18n("Activated")}</Badge>;
}

/** The actions, pinned at the foot of the card: none for an environment license, which this UI cannot change. */
function Footer({
  state,
  hasDbLicense,
  hasLicense,
  pending,
  onInstall,
  onRemove,
}: {
  state: EnterpriseEditionState;
  hasDbLicense: boolean;
  /** A valid license is in force: the button reads "Update", otherwise "Install". */
  hasLicense: boolean;
  pending: boolean;
  onInstall: () => void;
  onRemove: () => void;
}) {
  const { t_i18n } = useFormatter();
  const keyIcon = <Icon name="key-round" size={16} />;
  let actions: ReactNode = null;
  if (state.kind === "community") {
    actions = (
      <>
        <Button variant="outline" className="gap-1.5" onClick={onInstall}>
          {keyIcon}
          {t_i18n("Install License")}
        </Button>
        <EnterpriseCtaButtons withContactSales={false} />
      </>
    );
  } else if (state.kind === "ee_platform") {
    actions = (
      <Button className="gap-1.5" onClick={onInstall}>
        {keyIcon}
        {t_i18n("Install License")}
      </Button>
    );
  } else if (state.source !== "env_var") {
    actions = (
      <>
        {hasDbLicense && (
          <Button
            variant="outline"
            className="mr-auto gap-1.5 border-feedback-error-primary/30 text-feedback-error-primary hover:bg-feedback-error-primary/10 hover:text-feedback-error-primary"
            onClick={onRemove}
            disabled={pending}
          >
            <Icon name="trash-2" size={16} />
            {t_i18n("Remove License")}
          </Button>
        )}
        <Button variant="outline" className="gap-1.5" onClick={onInstall}>
          {keyIcon}
          {hasLicense ? t_i18n("Update License") : t_i18n("Install License")}
        </Button>
      </>
    );
  }
  if (!actions) return null;
  return (
    <div className="mt-auto flex flex-col gap-4">
      <Separator />
      <div className="flex flex-wrap items-center justify-end gap-2">{actions}</div>
    </div>
  );
}
