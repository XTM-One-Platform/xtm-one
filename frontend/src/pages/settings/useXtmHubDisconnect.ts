// SPDX-License-Identifier: Apache-2.0

/**
 * Disconnect of the Filigran Experience XTM Hub card (#3602): the unregister
 * half of the Hub tab handshake (`useXtmHubTab`) as a hook, behind a
 * confirmation the card asks first.
 *
 * `disconnect()` opens the Hub's unregister page in the named tab, from the
 * confirmation click itself, and waits for its answer. The local connection
 * data goes only once the Hub confirmed: an `unregister` answer calls
 * `DELETE /registration` (`useForgetXtmHubRegistration`, which sets the
 * registration cache and refreshes the status, so the card turns Not connected
 * with no reload). The Hub posts `unregister` even for a platform it did not
 * know, and the DELETE is idempotent, so XTM One cleans its data either way.
 * Nothing else ever deletes: the connection stays untouched, and Disconnect
 * can be tried again, when
 * - the user cancels on the Hub, or closes the Hub tab (both told as a neutral
 *   "cancelled" toast, as OpenCTI does),
 * - the Hub did not answer in time or the browser blocked the tab,
 * - the Hub answered with a registration instead of an unregistration, or the
 *   DELETE failed (an error toast).
 * `aborted` (the card's own Cancel, a newer `disconnect()`, leaving the page)
 * is silent, the user caused it.
 *
 * The toasts of the DELETE are the mutation's own (`onSuccess` / `onError` of
 * `useForgetXtmHubRegistration`), not `mutate()` callbacks: those are dropped
 * once the card is left, and the user still gets the outcome of a DELETE
 * already sent. One handshake at a time and the abort on unmount are
 * `useXtmHubTab`'s.
 */

import { useCallback } from "react";
import { useToast } from "@/components/ui/toast";
import { useFormatter } from "@/i18n";
import { useForgetXtmHubRegistration } from "@/hooks/api/useXtmHubApi";
import type { XtmHubRegistration } from "@/types";
import { useXtmHubTab, type XtmHubTabOutcome } from "./useXtmHubTab";

export function useXtmHubDisconnect({
  registration,
  hubUrl,
}: {
  registration: XtmHubRegistration | undefined;
  /** The Hub to disconnect from, already validated by `xtmHubRegistrationUrl`; `null` when there is none. */
  hubUrl: string | null;
}) {
  const { t_i18n } = useFormatter();
  const { toast: showToast } = useToast();
  const tab = useXtmHubTab({ registration, hubUrl });

  const fail = useCallback(
    (description: string) => showToast({ title: t_i18n("XTM Hub disconnection failed"), description, variant: "error" }),
    [showToast, t_i18n],
  );
  const forget = useForgetXtmHubRegistration({
    onSuccess: () => showToast({ title: t_i18n("This platform is no longer registered with the XTM Hub"), variant: "success" }),
    onError: (error) => fail(error.message),
  });
  // mutate is stable, the mutation result is a new object on every render.
  const { mutate: forgetMutate } = forget;

  const settle = (result: XtmHubTabOutcome) => {
    switch (result.outcome) {
      case "unregister":
        forgetMutate();
        break;
      case "register":
        // An answer to another request: never read as an unregistration, nothing is deleted.
        fail(t_i18n("The XTM Hub did not answer with an unregistration. Try again."));
        break;
      case "cancel":
      case "closed":
        showToast({ title: t_i18n("XTM Hub disconnection cancelled. This platform is still connected."), variant: "info" });
        break;
      case "blocked":
        fail(t_i18n("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again."));
        break;
      case "timeout":
        fail(t_i18n("The XTM Hub did not answer in time. Try again."));
        break;
      case "aborted":
        break;
      default: {
        const unreachable: never = result;
        throw new Error(`Unhandled XTM Hub handshake outcome: ${JSON.stringify(unreachable)}`);
      }
    }
  };

  /** Call it synchronously from the confirmation click: the browser blocks a tab opened later. */
  const disconnect = () => tab.start("unregister", settle);

  return { waiting: tab.waiting, disconnect, cancel: tab.cancel, forget };
}
