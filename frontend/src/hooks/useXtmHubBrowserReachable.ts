// SPDX-License-Identifier: Apache-2.0

/**
 * Whether this browser reaches the XTM Hub, the browser side of the card's
 * reachability (the backend's is `hub_reachable`, `useXtmHubRegistrationStatus`).
 * A `HEAD` with `no-cors` to the Hub's `/health` (`xtmHubProbeUrl`): it answers
 * only "a server replied" (an opaque response), never the status code, which is
 * the backend's check. A network error or the 5 s timeout reads `unreachable`.
 *
 * A probe the page's own Content Security Policy blocked (`connect-src`, seen as
 * a `securitypolicyviolation` event for that address) says nothing about the
 * network: it reads `unknown`, which never locks an action. That is a
 * classification, not a retry. It covers a Hub registered in this tab (the
 * policy of the loaded document does not name it yet) and a proxy that adds a
 * policy of its own.
 *
 * The result is kept with the address it was measured for, so the answer for a
 * previous address is never reported for the current one; `pending` meanwhile.
 * `undefined` (the registration is not loaded) is `pending`, `null` (no web
 * address to probe) is `unreachable`.
 */

import { useEffect, useState } from "react";
import type { XtmHubReachability } from "@/lib/xtm-hub";

const PROBE_TIMEOUT_MS = 5000;

type Probe = { url: string; result: Exclude<XtmHubReachability, "pending"> };

/** Whether a violation event is the page policy refusing a connection to the probed Hub. */
function blocksProbe(event: Event, probeUrl: string): boolean {
  const { blockedURI, violatedDirective, effectiveDirective, disposition } = event as Partial<SecurityPolicyViolationEvent>;
  // A report-only policy blocks nothing: the failure is the network's.
  if (disposition === "report") return false;
  const directive = effectiveDirective || violatedDirective || "";
  if (!directive.startsWith("connect-src") || !blockedURI) return false;
  try {
    return new URL(blockedURI).origin === new URL(probeUrl).origin;
  } catch {
    return false;
  }
}

export function useXtmHubBrowserReachable(url: string | null | undefined): XtmHubReachability {
  const [probe, setProbe] = useState<Probe | null>(null);

  useEffect(() => {
    if (!url) {
      setProbe(null);
      return undefined;
    }
    let cancelled = false;
    let blocked = false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
    const onViolation = (event: Event) => {
      if (blocksProbe(event, url)) blocked = true;
    };
    document.addEventListener("securitypolicyviolation", onViolation);

    const run = async () => {
      let result: Probe["result"];
      try {
        await fetch(url, { method: "HEAD", mode: "no-cors", signal: controller.signal });
        result = "reachable";
      } catch {
        // The violation event is queued beside the rejection, in no set order: let it land.
        await new Promise<void>((resolve) => setTimeout(resolve, 0));
        result = blocked ? "unknown" : "unreachable";
      } finally {
        clearTimeout(timeout);
      }
      if (!cancelled) setProbe({ url, result });
    };
    void run();

    return () => {
      cancelled = true;
      clearTimeout(timeout);
      controller.abort();
      document.removeEventListener("securitypolicyviolation", onViolation);
    };
  }, [url]);

  if (url === undefined) return "pending";
  if (!url) return "unreachable";
  return probe?.url === url ? probe.result : "pending";
}
