// SPDX-License-Identifier: Apache-2.0

/**
 * The Hub tab handshake of the XTM Hub registration (`startXtmHubHandshake` of
 * `lib/xtm-hub.ts`, #3600) as a hook, shared by the two actions of the
 * Filigran Experience XTM Hub card that run it: Connect (`useXtmHubConnect`,
 * #3601) and Disconnect (`useXtmHubDisconnect`, #3602).
 *
 * `start(action, onOutcome)` opens the Hub's register or unregister page in the
 * named tab, with this platform's parameters, and waits for the answer; call
 * it synchronously from the click, or the browser blocks the tab. `onOutcome`
 * gets how the handshake ended, once, and only while it is still the current
 * one: a newer `start()`, a `cancel()` or leaving the page took over otherwise,
 * and its answer is dropped. `waiting` is true from `start()` until it ends.
 *
 * One handshake at a time: a new `start()` aborts the running one first, every
 * handshake opening the same named tab. `cancel()` and leaving the page abort
 * it for good: its listener and timers go, the Hub tab is closed (a
 * confirmation left open there would act with nobody listening), and nothing
 * is settled.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { platformOrigin } from "@/lib/base-path";
import { startXtmHubHandshake } from "@/lib/xtm-hub";
import { useEdition, usePlatformName } from "@/hooks/usePlatformConfig";
import type { XtmHubRegistration } from "@/types";

type Handshake = ReturnType<typeof startXtmHubHandshake>;
export type XtmHubTabOutcome = Awaited<Handshake["outcome"]>;

export function useXtmHubTab({
  registration,
  hubUrl,
}: {
  registration: XtmHubRegistration | undefined;
  /** The Hub to open, already validated by `xtmHubRegistrationUrl`; `null` when there is none. */
  hubUrl: string | null;
}) {
  const edition = useEdition();
  const platformName = usePlatformName("XTM One");

  const handshakeRef = useRef<Handshake | null>(null);
  const [waiting, setWaiting] = useState(false);

  /** Call it synchronously from the click: the browser blocks a tab opened later. */
  const start = (action: "register" | "unregister", onOutcome: (result: XtmHubTabOutcome, hubUrl: string) => void) => {
    if (!registration || hubUrl === null) return;
    handshakeRef.current?.abort();
    // Not `noopener`: the Hub page posts its answer to this window (the handshake opens the tab that way).
    const handshake = startXtmHubHandshake({
      action,
      params: {
        hubUrl,
        platformId: registration.register_params.platform_id,
        platformUrl: platformOrigin(),
        platformTitle: platformName,
        platformContract: edition === "enterprise" ? "EE" : "CE",
        platformVersion: registration.register_params.platform_version,
      },
      window,
    });
    handshakeRef.current = handshake;
    setWaiting(true);
    void handshake.outcome.then((result) => {
      // A newer start(), a cancel or an unmount took over: this answer is not the current one's.
      if (handshakeRef.current !== handshake) return;
      handshakeRef.current = null;
      setWaiting(false);
      onOutcome(result, hubUrl);
    });
  };

  const cancel = useCallback(() => {
    const handshake = handshakeRef.current;
    handshakeRef.current = null;
    setWaiting(false);
    handshake?.abort({ closeTab: true });
  }, []);

  // Leaving the page ends the handshake: its listener and timers go with it, and the Hub tab is closed.
  useEffect(
    () => () => {
      const handshake = handshakeRef.current;
      handshakeRef.current = null;
      handshake?.abort({ closeTab: true });
    },
    [],
  );

  return { waiting, start, cancel };
}
