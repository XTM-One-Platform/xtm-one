// SPDX-License-Identifier: Apache-2.0

/**
 * The legacy XTM Hub registration flow, shared by the two cards that run it:
 * Settings > Platform (`XtmHubRegistrationCard`) and, for Disconnect only,
 * Filigran Experience (`XtmHubExperienceCard`: its Connect runs the Hub tab
 * handshake, `useXtmHubConnect`). It goes with the legacy card (#4434) and
 * once Disconnect goes through the Hub (#4431).
 *
 * The Hub page `/redirect/register-xtmone` (or `unregister-xtmone`) is opened
 * in a popup - never `noopener`, or it could not post back - and posts its
 * answer to this window. Only a message from that popup, from the Hub's exact
 * origin and with the `state` generated here is read
 * (`readXtmHubRegistrationMessage`): a platform token goes to the backend,
 * which stores it once the Hub confirms it; an unregister answer forgets the
 * registration.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useToast } from "@/components/ui/toast";
import { useFormatter } from "@/i18n";
import { platformOrigin } from "@/lib/base-path";
import { randomId } from "@/lib/random-id";
import {
  readXtmHubRegistrationMessage,
  xtmHubOrigin,
  xtmHubRegistrationPageUrl,
} from "@/lib/xtm-hub";
import { useForgetXtmHubRegistration, useRegisterXtmHub } from "@/hooks/api/useXtmHubApi";
import { useEdition, usePlatformName } from "@/hooks/usePlatformConfig";
import type { XtmHubRegistration } from "@/types";

const POPUP_NAME = "xtm-hub-registration";
const POPUP_FEATURES = "popup,width=980,height=820";
const POPUP_POLL_MS = 500;

type Waiting = { action: "register" | "unregister"; popup: Window; state: string; hubOrigin: string; hubUrl: string };

export function useXtmHubLegacyFlow({
  registration,
  hubUrl,
  onRegistered,
}: {
  registration: XtmHubRegistration | undefined;
  /** The validated Hub the popup targets, `null` when there is none (a refused address). */
  hubUrl: string | null;
  /** Runs once the Hub confirmed a token, whether it came from the popup or was pasted. */
  onRegistered?: () => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast: showToast } = useToast();
  const edition = useEdition();
  const platformName = usePlatformName("XTM One");
  const register = useRegisterXtmHub();
  const forget = useForgetXtmHubRegistration();
  // The effect below depends on these, not on the mutation results: those
  // are new objects on every render, mutate is stable.
  const { mutate: registerMutate } = register;
  const { mutate: forgetMutate } = forget;

  const [waiting, setWaiting] = useState<Waiting | null>(null);
  const waitingRef = useRef<Waiting | null>(null);
  waitingRef.current = waiting;
  // Read at call time: a callback that changes on every render must not re-arm the message listener.
  const onRegisteredRef = useRef(onRegistered);
  onRegisteredRef.current = onRegistered;

  const fail = useCallback(
    (description: string) => showToast({ title: t_i18n("XTM Hub registration failed"), description, variant: "error" }),
    [showToast, t_i18n],
  );

  /** Send a platform token to the backend; `onRegistered` runs once the Hub confirmed it. */
  const saveToken = useCallback(
    (token: string, url: string) =>
      registerMutate(
        { hub_url: url, token },
        {
          onSuccess: () => {
            onRegisteredRef.current?.();
            showToast({ title: t_i18n("This platform is registered with the XTM Hub"), variant: "success" });
          },
          onError: (error) => fail(error.message),
        },
      ),
    [registerMutate, showToast, t_i18n, fail],
  );

  // One listener while a popup is open: the first message that reads as the
  // Hub's answer ends the wait.
  useEffect(() => {
    if (!waiting) return;
    const onMessage = (event: MessageEvent) => {
      const current = waitingRef.current;
      if (!current) return;
      const message = readXtmHubRegistrationMessage(
        { data: event.data, origin: event.origin, source: event.source },
        { hubOrigin: current.hubOrigin, popup: current.popup, state: current.state },
      );
      if (!message) return;
      setWaiting(null);
      current.popup.close();
      if (message.action === "register" && current.action === "register") {
        saveToken(message.token, current.hubUrl);
      } else if (message.action === "unregister" && current.action === "unregister") {
        forgetMutate(undefined, {
          onSuccess: () => showToast({ title: t_i18n("This platform is no longer registered with the XTM Hub"), variant: "success" }),
          onError: (error) => fail(error.message),
        });
      }
    };
    const timer = window.setInterval(() => {
      if (waitingRef.current?.popup.closed) setWaiting(null);
    }, POPUP_POLL_MS);
    window.addEventListener("message", onMessage);
    return () => {
      window.removeEventListener("message", onMessage);
      window.clearInterval(timer);
    };
  }, [waiting, saveToken, forgetMutate, showToast, t_i18n, fail]);

  const openHubPage = (action: "register" | "unregister") => {
    if (!registration || hubUrl === null) return;
    const state = randomId();
    const url = xtmHubRegistrationPageUrl(action, {
      hubUrl,
      platformId: registration.register_params.platform_id,
      platformUrl: platformOrigin(),
      platformTitle: platformName,
      platformContract: edition === "enterprise" ? "EE" : "CE",
      platformVersion: registration.register_params.platform_version,
      state,
    });
    // Not `noopener`: the Hub page posts its answer to this window.
    const popup = window.open(url, POPUP_NAME, POPUP_FEATURES);
    if (!popup) {
      fail(t_i18n("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again."));
      return;
    }
    setWaiting({ action, popup, state, hubOrigin: xtmHubOrigin(hubUrl), hubUrl });
  };

  const cancel = () => {
    waiting?.popup.close();
    setWaiting(null);
  };

  return { waiting, openHubPage, cancel, saveToken, fail, register, forget };
}
