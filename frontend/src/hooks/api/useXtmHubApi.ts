// SPDX-License-Identifier: Apache-2.0

/** This platform's registration with the XTM Hub (its card on Settings > Platform or the Filigran Experience page, see `xtmHubRegistrationPath`; the home dashboard pill). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { XtmHubRegistration, XtmHubRegistrationStatusInfo } from "@/types";

const REGISTRATION_KEY = ["xtm-hub", "registration"] as const;
const STATUS_KEY = ["xtm-hub", "registration", "status"] as const;
// Not under REGISTRATION_KEY: invalidating the registration must never re-send the check.
const CHECK_ON_LOAD_KEY = ["xtm-hub", "check-on-load"] as const;

/** The registration and what the Hub's register page needs (admin). */
export function useXtmHubRegistration(enabled = true) {
  return useQuery<XtmHubRegistration>({
    queryKey: REGISTRATION_KEY,
    queryFn: () => api.get("/xtm-hub/registration"),
    enabled,
  });
}

/** The coarse registration status the home dashboard pill shows (any user). */
export function useXtmHubRegistrationStatus() {
  return useQuery<XtmHubRegistrationStatusInfo>({
    queryKey: STATUS_KEY,
    queryFn: () => api.get("/xtm-hub/registration/status"),
    staleTime: 60_000,
  });
}

/** What a caller tells of the outcome at the mutation level: it runs even when the caller is gone by then, unlike a `mutate()` callback. */
interface RegistrationMutationCallbacks {
  onSuccess?: () => void;
  onError?: (error: Error) => void;
}

function useRegistrationMutation<TVariables>(
  mutationFn: (variables: TVariables) => Promise<XtmHubRegistration>,
  callbacks?: RegistrationMutationCallbacks,
) {
  const qc = useQueryClient();
  return useMutation<XtmHubRegistration, Error, TVariables>({
    mutationFn,
    onSuccess: (registration) => {
      qc.setQueryData(REGISTRATION_KEY, registration);
      qc.invalidateQueries({ queryKey: STATUS_KEY });
      callbacks?.onSuccess?.();
    },
    onError: callbacks?.onError,
    // A caller that tells its own error would otherwise show it twice: the app-wide "Error" toast too.
    meta: callbacks?.onError ? { suppressGlobalErrorToast: true } : undefined,
  });
}

/** Store the platform token the Hub's page posted back, once the Hub confirms it. */
export function useRegisterXtmHub() {
  return useRegistrationMutation((body: { hub_url: string; token: string }) =>
    api.post("/xtm-hub/registration", body),
  );
}

/** Ask the Hub about the registration now. */
export function useCheckXtmHubRegistration() {
  return useRegistrationMutation((_: void) => api.post("/xtm-hub/registration/check", {}));
}

/**
 * Ask the Hub about the registration once per visit of the card that calls
 * this, the way a page load does.
 *
 * A query, not a mutation fired from an effect: React.StrictMode (the dev
 * build) mounts, unmounts and remounts the component, and a mutation observer
 * that was unsubscribed in between never receives its mutation's result, so
 * the card would wait for ever. A query is shared by key: the remount joins the
 * check already in flight instead of sending another, and a later visit (the
 * data is stale at once: `staleTime: 0`, not the app-wide 30 s) asks again.
 * The answer feeds the registration, and the status is read anew, as for the
 * mutations above.
 *
 * A failed check is the card's to report (its `checkError` effect), never the
 * page's: `throwOnError: false`, or the app-wide policy would send a rejected
 * check, which has no data on screen, to the page's error boundary and replace
 * the whole Filigran Experience page.
 */
export function useXtmHubCheckOnLoad() {
  const qc = useQueryClient();
  return useQuery<XtmHubRegistration, Error>({
    queryKey: CHECK_ON_LOAD_KEY,
    queryFn: async () => {
      const registration = await api.post<XtmHubRegistration>("/xtm-hub/registration/check", {});
      qc.setQueryData(REGISTRATION_KEY, registration);
      void qc.invalidateQueries({ queryKey: STATUS_KEY });
      return registration;
    },
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    staleTime: 0,
    throwOnError: false,
  });
}

/**
 * Forget the registration locally (`DELETE /xtm-hub/registration`, idempotent). The Filigran Experience card
 * calls it only after the Hub's `unregister` message (`useXtmHubDisconnect`); Settings > Platform calls it
 * for Forget locally and after the Hub's unregister popup.
 */
export function useForgetXtmHubRegistration(callbacks?: RegistrationMutationCallbacks) {
  return useRegistrationMutation((_: void) => api.delete("/xtm-hub/registration"), callbacks);
}
