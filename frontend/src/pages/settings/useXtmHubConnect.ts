// SPDX-License-Identifier: Apache-2.0

/**
 * Connect (and Reconnect) of the Filigran Experience XTM Hub card (#3601): the
 * register half of the Hub tab handshake, `startXtmHubHandshake` of
 * `lib/xtm-hub.ts` (#3600), as a hook.
 *
 * `connect()` opens the Hub's register page in the named tab, from the click
 * itself, and waits for its answer. Every way the handshake can end is
 * handled here: a `register` answer sends the platform token to the backend
 * (`useRegisterXtmHub` stores the registration it returns and refreshes the
 * status, so the card turns Connected with no reload); `blocked`, `closed`,
 * `timeout` and an answer that is not a register one are told in a toast;
 * `cancel` (the user cancelled on the Hub) and `aborted` (our own Cancel or
 * leaving the page) are silent, the user caused both. A token is never sent
 * for an unregister answer.
 *
 * One handshake at a time: a new `connect()` aborts the running one first,
 * every handshake opening the same named tab (left open, the restart reuses
 * it). Our Cancel and leaving the page abort it for good (`useXtmHubTab`'s):
 * they remove its listener and timers and close the Hub tab, so a confirmation
 * left open there cannot register a platform that never gets its token.
 * Disconnect is not here: it is `useXtmHubDisconnect` (#3602).
 */

import { useCallback } from "react";
import { useToast } from "@/components/ui/toast";
import { useFormatter } from "@/i18n";
import { useRegisterXtmHub } from "@/hooks/api/useXtmHubApi";
import type { XtmHubRegistration } from "@/types";
import { useXtmHubTab, type XtmHubTabOutcome } from "./useXtmHubTab";

export function useXtmHubConnect({
  registration,
  hubUrl,
}: {
  registration: XtmHubRegistration | undefined;
  /** The Hub to register with, already validated by `xtmHubRegistrationUrl`; `null` when there is none. */
  hubUrl: string | null;
}) {
  const { t_i18n } = useFormatter();
  const { toast: showToast } = useToast();
  const tab = useXtmHubTab({ registration, hubUrl });
  const register = useRegisterXtmHub();
  // mutate is stable, the mutation result is a new object on every render.
  const { mutate: registerMutate } = register;

  const fail = useCallback(
    (description: string) => showToast({ title: t_i18n("XTM Hub registration failed"), description, variant: "error" }),
    [showToast, t_i18n],
  );

  const settle = (result: XtmHubTabOutcome, target: string) => {
    switch (result.outcome) {
      case "register":
        registerMutate(
          { hub_url: target, token: result.token },
          {
            onSuccess: () => showToast({ title: t_i18n("This platform is registered with the XTM Hub"), variant: "success" }),
            onError: (error) => fail(error.message),
          },
        );
        break;
      case "blocked":
        fail(t_i18n("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again."));
        break;
      case "closed":
        fail(t_i18n("The XTM Hub window closed or stopped answering. Try again."));
        break;
      case "timeout":
        fail(t_i18n("The XTM Hub did not answer in time. Try again."));
        break;
      case "unregister":
        // An answer to another request: never read as a registration, never a token to send.
        fail(t_i18n("The XTM Hub did not answer with a registration. Try again."));
        break;
      case "cancel":
      case "aborted":
        break;
      default: {
        const unreachable: never = result;
        throw new Error(`Unhandled XTM Hub handshake outcome: ${JSON.stringify(unreachable)}`);
      }
    }
  };

  /** Call it synchronously from the click: the browser blocks a tab opened later. */
  const connect = () => tab.start("register", settle);

  return { waiting: tab.waiting, connect, cancel: tab.cancel, register };
}
