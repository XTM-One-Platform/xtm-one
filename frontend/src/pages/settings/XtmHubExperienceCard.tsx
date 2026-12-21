// SPDX-License-Identifier: Apache-2.0

/**
 * The XTM Hub card of Administration > Filigran Experience (#3599), drawn as
 * OpenCTI's Filigran Experience card (`experience-card.tsx`): Connected,
 * Connectivity lost or Not connected, with the connection date, the last
 * check, who connected the platform and the Hub workspace, and the actions the
 * state allows. Settings > Platform keeps `XtmHubRegistrationCard`.
 *
 * - The Hub is asked once per visit (`POST /xtm-hub/registration/check` on
 *   mount, no Check now button); the body waits for the answer and the last
 *   known data stays when the check fails (a toast says so). The check runs
 *   even for an unregistered platform: the backend forgets its cached
 *   reachability with it, so the Connect action never reads a stale answer.
 * - Connect (Not connected, Connectivity lost) and Disconnect (Connected) run
 *   the Hub tab handshake (`useXtmHubConnect`, #3601; `useXtmHubDisconnect`,
 *   #3602). Disconnect asks for a confirmation first, and its confirm click
 *   opens the Hub tab itself (a tab opened later is blocked); the local data
 *   goes only once the Hub confirmed. Both are
 *   visible but locked, with the reason shown, while the backend
 *   (`hub_reachable`) or the browser (`useXtmHubBrowserReachable`) cannot reach
 *   the Hub, or while no valid Hub address is known, and absent on a trial
 *   platform, which is the XTM Hub trial's own. Only one of the two flows runs
 *   at a time (the buttons are locked while either waits). The platform-token
 *   paste fallback and Forget locally are on Settings > Platform only.
 * - Landing from the Hub's Connect link (#3605): the page passes `landing`; once
 *   the registration is loaded and the check has settled (answered or failed), the
 *   card consumes the request and, when Connect is offered (not on a trial platform,
 *   not while Connected), opens an Authorize dialog naming the Hub. Its confirm
 *   click is the user gesture that opens the Hub tab, like Disconnect's. The
 *   dialog opens even when the Hub cannot be reached: Confirm is then locked,
 *   with the reason shown.
 * - Rows: the workspace row keeps its place with an empty value until the Hub
 *   has named it (never a placeholder), and is not drawn when Not connected.
 */

import { useEffect, useRef, useState } from "react";
import { Alert, Button as FdsButton, Icon, Spinner } from "@filigran/design-system";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import { ToneBadge } from "@/components/ui/tone-badge";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { formatDate, formatDateTime, safeExternalUrl } from "@/lib/utils";
import {
  isTrialLicense,
  xtmHubActions,
  xtmHubConnection,
  xtmHubDisplayOrigin,
  xtmHubProbeUrl,
  xtmHubReachability,
  xtmHubRegistrationUrl,
  xtmHubUrl,
} from "@/lib/xtm-hub";
import {
  useXtmHubCheckOnLoad,
  useXtmHubRegistration,
  useXtmHubRegistrationStatus,
} from "@/hooks/api/useXtmHubApi";
import { useXTMLicense } from "@/hooks/usePlatformConfig";
import { useXtmHubBrowserReachable } from "@/hooks/useXtmHubBrowserReachable";
import {
  ExperienceCard,
  ExperienceDetailList,
  ExperienceDetailRow,
  ExperienceFeatureGrid,
  ExperienceFeatureTile,
  ExperienceHeadline,
} from "./experience-card";
import { useXtmHubConnect } from "./useXtmHubConnect";
import { useXtmHubDisconnect } from "./useXtmHubDisconnect";

const REASONS_ID = "xtm-hub-unreachable";

/** A value drawn as a neutral chip, cut at the end of a narrow row. */
function ValueChip({ children }: { children: string }) {
  return (
    <ToneBadge tone="neutral" className="max-w-full">
      <span className="min-w-0 truncate">{children}</span>
    </ToneBadge>
  );
}

export function XtmHubExperienceCard({
  landing,
}: {
  /** The page asked for the Authorize dialog (`useXtmHubConnectLanding`); absent where the card has no such landing. */
  landing?: { requested: boolean; consume: () => void };
}) {
  const { t_i18n } = useFormatter();
  const { toast: showToast } = useToast();
  const trial = isTrialLicense(useXTMLicense());
  const { data: registration } = useXtmHubRegistration();
  const hubStatus = useXtmHubRegistrationStatus();
  const check = useXtmHubCheckOnLoad();
  const { refetch: refetchStatus } = hubStatus;

  // The Hub the actions target: the stored one, else the default one, through the registration rule (https, or
  // http on this machine only). An address it refuses is `null`, which locks both actions.
  const targetHubUrl = registration
    ? xtmHubRegistrationUrl(registration.hub_url ?? registration.default_hub_url)
    : null;
  const connectFlow = useXtmHubConnect({ registration, hubUrl: targetHubUrl });
  const disconnectFlow = useXtmHubDisconnect({ registration, hubUrl: targetHubUrl });
  const waiting = connectFlow.waiting || disconnectFlow.waiting;
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [authorizeOpen, setAuthorizeOpen] = useState(false);
  // The waiting notice replaces the button the click came from: its Cancel takes the focus, or the dialog's
  // focus return would land on a removed node.
  const cancelWaitingRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (waiting) cancelWaitingRef.current?.focus();
  }, [waiting]);

  // The check is a query shared by key, so StrictMode's remount joins it instead of losing its answer or asking twice.
  const checkError = check.error;
  const reported = useRef<Error | null>(null);
  useEffect(() => {
    if (!checkError || reported.current === checkError) return;
    reported.current = checkError;
    showToast({ title: t_i18n("XTM Hub registration failed"), description: checkError.message, variant: "error" });
    // A failed check updates nothing by itself: read the backend's reachability anew.
    void refetchStatus();
  }, [checkError, showToast, t_i18n, refetchStatus]);

  const checking = check.isPending || check.isFetching;
  const backend = hubStatus.isError
    ? "unknown"
    : xtmHubReachability(hubStatus.data?.hub_reachable, checking || hubStatus.isFetching);
  // The Hub a click opens: the stored one, else the default one (no address field on this card).
  // A stored address that is not a web one (a backend that stored garbage) opens nothing and hints nothing.
  const hubOrigin = xtmHubDisplayOrigin(targetHubUrl);
  const probed = useXtmHubBrowserReachable(registration ? xtmHubProbeUrl(targetHubUrl) : undefined);
  // No web address to probe is not the browser's fault: it reads unknown, so no reason blames it.
  const browser = registration && hubOrigin === null ? "unknown" : probed;

  const { state, platformIdChanged, showOrganization, organizationName } = xtmHubConnection(registration);
  const actions = xtmHubActions({ state, trial, backend, browser });
  const reasons = (actions.connect ?? actions.disconnect)?.reasons ?? [];
  const reasonText = reasons
    .map((reason) => (reason === "backend" ? t_i18n("XTM One cannot reach the XTM Hub.") : t_i18n("Your browser cannot reach the XTM Hub.")))
    .join(" ");
  const hubLink = registration
    ? safeExternalUrl(xtmHubUrl({ base_url: registration.hub_url }, registration.default_hub_url))
    : undefined;
  const canConnect = actions.connect !== null;

  // The Hub's Connect link: act on the request once the card knows what it can offer, then drop it.
  const landingRequested = landing?.requested ?? false;
  const consumeLanding = landing?.consume;
  const landingHandled = useRef(false);
  const landingReady = !!registration && !checking;
  useEffect(() => {
    if (!landingRequested) {
      landingHandled.current = false;
      return;
    }
    if (!landingReady || landingHandled.current) return;
    landingHandled.current = true;
    consumeLanding?.();
    if (canConnect) setAuthorizeOpen(true);
  }, [landingRequested, landingReady, canConnect, consumeLanding]);

  const busy = connectFlow.register.isPending || disconnectFlow.forget.isPending || waiting;
  const describedBy = reasons.length > 0 ? REASONS_ID : undefined;

  const connectHint = hubOrigin ? t_i18n("Connects this platform to {hub}.", { hub: hubOrigin }) : undefined;
  const connectButton = actions.connect && (
    <Tip content={reasonText || connectHint} wrap="auto">
      <FdsButton
        variant="highlight"
        priority="secondary"
        disabled={actions.connect.disabled || busy || hubOrigin === null}
        aria-describedby={describedBy}
        onClick={connectFlow.connect}
      >
        {t_i18n("Connect to XTM Hub")}
      </FdsButton>
    </Tip>
  );
  const disconnectButton = actions.disconnect && (
    <Tip content={reasonText || undefined} wrap="auto">
      <FdsButton
        variant="destructive"
        priority="secondary"
        disabled={actions.disconnect.disabled || busy || hubOrigin === null}
        aria-describedby={describedBy}
        onClick={() => setConfirmOpen(true)}
      >
        {t_i18n("Disconnect from XTM Hub")}
      </FdsButton>
    </Tip>
  );
  // The design system paints a gradient label itself only on a real button: on the link, the label carries it.
  const openLink = hubLink && (
    <FdsButton variant="highlight" priority="secondary" asChild>
      <a href={hubLink} target="_blank" rel="noopener noreferrer" className="gap-1.5">
        <span className="text-gradient-focus">{t_i18n("Open XTM Hub")}</span>
        <Icon name="external-link" size={16} aria-hidden />
      </a>
    </FdsButton>
  );
  const waitingNotice = waiting ? (
    <div className="flex items-center gap-2 content-base text-default-secondary" role="status">
      <Spinner size="sm" tone="inherit" />
      {t_i18n("Waiting for the XTM Hub window...")}
      <FdsButton ref={cancelWaitingRef} priority="tertiary" onClick={connectFlow.waiting ? connectFlow.cancel : disconnectFlow.cancel}>
        {t_i18n("Cancel")}
      </FdsButton>
    </div>
  ) : null;
  // The order OpenCTI draws: the Hub link last once connected or lost, first when not connected.
  const footer = !registration ? undefined : (
    <>
      {state === "not_connected" && openLink}
      {waitingNotice ?? (
        <>
          {disconnectButton}
          {connectButton}
        </>
      )}
      {state !== "not_connected" && openLink}
      <ConfirmDialog
        open={authorizeOpen}
        onOpenChange={setAuthorizeOpen}
        title={t_i18n("Authorize connection")}
        description={t_i18n(
          "XTM One opens {hub} in a new tab so that you can connect this platform to it. Nothing is connected until you confirm there.",
          { hub: hubOrigin ?? t_i18n("XTM Hub") },
        )}
        confirmLabel={t_i18n("Connect to XTM Hub")}
        cancelLabel={t_i18n("Cancel")}
        variant="default"
        confirmDisabled={!actions.connect || actions.connect.disabled || busy || hubOrigin === null}
        // The Hub tab opens from this very click: a tab opened after an await is blocked by the browser.
        onConfirm={connectFlow.connect}
      >
        {reasons.length > 0 && (
          <Alert
            severity="warning"
            title={t_i18n("Connecting is unavailable until the XTM Hub can be reached.")}
            description={reasonText}
          />
        )}
        {hubOrigin === null && (
          <Alert
            severity="warning"
            title={t_i18n("The XTM Hub address on record cannot be used for a connection.")}
            description={t_i18n(
              "Use Forget locally on Settings > Platform to remove the registration, then connect again.",
            )}
          />
        )}
      </ConfirmDialog>
      <ConfirmDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t_i18n("Disconnect from the XTM Hub?")}
        description={t_i18n(
          "XTM One opens the XTM Hub in a new tab to remove this platform there. Once the XTM Hub confirms, XTM One forgets the connection: the stored token, who connected it and the workspace. Nothing changes if you cancel or close the tab.",
        )}
        confirmLabel={t_i18n("Disconnect")}
        cancelLabel={t_i18n("Cancel")}
        variant="danger"
        // The Hub tab opens from this very click: a tab opened after an await is blocked by the browser.
        onConfirm={disconnectFlow.disconnect}
      />
    </>
  );

  return (
    <ExperienceCard
      id="xtm-hub"
      data-testid="experience-xtm-hub-card"
      icon={<Icon name="network" size={24} aria-hidden />}
      overline={t_i18n("Filigran Experience")}
      title={t_i18n("XTM Hub")}
      busy={!registration || checking}
      footer={footer}
    >
      {!registration || checking ? (
        <div className="flex items-center gap-2 content-base text-default-secondary" role="status">
          <Spinner size="sm" tone="inherit" />
          {t_i18n("Checking the XTM Hub connection...")}
        </div>
      ) : (
        <>
          {state === "not_connected" ? (
            <>
              <ExperienceHeadline>{t_i18n("Extend and scale your XTM One experience")}</ExperienceHeadline>
              <p className="content-base text-default-secondary">
                {t_i18n(
                  "XTM Hub is a central forum to access resources, share tradecraft, and optimize the use of Filigran's products, fostering collaboration and empowering the community.",
                )}
              </p>
              <ExperienceDetailList>
                <ExperienceDetailRow label={t_i18n("Connection status")} divider={false}>
                  <ToneBadge tone="neutral">{t_i18n("Not connected")}</ToneBadge>
                </ExperienceDetailRow>
              </ExperienceDetailList>
              {platformIdChanged && (
                <Alert
                  severity="warning"
                  title={t_i18n("This platform's identifier changed since it was registered. Register it again to keep it on the XTM Hub.")}
                />
              )}
              <ExperienceFeatureGrid>
                <ExperienceFeatureTile icon={<Icon name="rocket" size={16} aria-hidden />} label={t_i18n("XTM Platform free trial")} />
                <ExperienceFeatureTile icon={<Icon name="layout-grid" size={16} aria-hidden />} label={t_i18n("Pre-built content")} />
                <ExperienceFeatureTile icon={<Icon name="map" size={16} aria-hidden />} label={t_i18n("XTM Platform Roadmap")} />
                <ExperienceFeatureTile icon={<Icon name="graduation-cap" size={16} aria-hidden />} label={t_i18n("Academy")} />
              </ExperienceFeatureGrid>
            </>
          ) : (
            <>
              <ExperienceHeadline>
                {t_i18n("Experience valuable threat management resources in the XTM Hub")}
              </ExperienceHeadline>
              <ExperienceDetailList>
                <ExperienceDetailRow label={t_i18n("Connection status")}>
                  <ToneBadge tone={state === "connected" ? "green" : "red"}>
                    {state === "connected" ? t_i18n("Connected") : t_i18n("Connectivity lost")}
                  </ToneBadge>
                </ExperienceDetailRow>
                {state === "connected" && (
                  <ExperienceDetailRow label={t_i18n("Connection date")}>
                    {registration.registered_at && <ValueChip>{formatDate(registration.registered_at)}</ValueChip>}
                  </ExperienceDetailRow>
                )}
                <ExperienceDetailRow label={t_i18n("Last successful check")}>
                  {registration.last_check_at && <ValueChip>{formatDateTime(registration.last_check_at)}</ValueChip>}
                </ExperienceDetailRow>
                {state === "connected" && (
                  <ExperienceDetailRow label={t_i18n("Connected by")}>
                    <ValueChip>{registration.connected_by_name ?? t_i18n("Not applicable")}</ValueChip>
                  </ExperienceDetailRow>
                )}
                {showOrganization && (
                  <ExperienceDetailRow label={t_i18n("Workspace")} divider={false}>
                    {organizationName && <ValueChip>{organizationName}</ValueChip>}
                  </ExperienceDetailRow>
                )}
              </ExperienceDetailList>
            </>
          )}
          {reasons.length > 0 && (
            <Alert
              id={REASONS_ID}
              severity="warning"
              title={t_i18n("Connect and Disconnect are unavailable until the XTM Hub can be reached.")}
              description={reasonText}
            />
          )}
        </>
      )}
    </ExperienceCard>
  );
}
