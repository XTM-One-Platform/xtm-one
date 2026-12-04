// SPDX-License-Identifier: Apache-2.0

import { Navigate } from "react-router-dom";
import { AlertTriangle, RefreshCw } from "lucide-react";

import { EmptyState } from "@/components/ui/empty-state";
import { PageSkeleton } from "@/components/ui/skeleton";
import { useFeatureFlagResolved } from "@/hooks/useFeatureFlag";
import type { FeatureFlag } from "@/lib/utils";

/* A page behind a feature flag: a direct URL redirects home while the flag is
 * off rather than rendering it. The visual builder canvas is behind
 * `FLOW_BUILDER` while it is not announced externally (its ⌘K commands are
 * gone for the same reason), the Video Studio behind `VIDEO_STUDIO`.
 *
 * `/flows` itself is deliberately NOT gated: that page's Agent-to-agent map
 * (with its Schedule view) and Fleets tabs do not touch a flow endpoint. Only
 * its `Flows` library tab is hidden, by `Flows.tsx`.
 *
 * Waits for `/auth/config` before deciding (`isResolved`): the flag reads as
 * off until the config lands, and redirecting on that would bounce every deep
 * link and hard refresh to the dashboard on an instance where it IS on. */
export function FeatureFlagGate({ flag, children }: { flag: FeatureFlag; children: React.ReactNode }) {
  const { enabled, isResolved, isError } = useFeatureFlagResolved(flag);
  /* An unfetchable config is not an answer. Redirecting on it would render a
     real outage as a plausible bounce to the dashboard — indistinguishable, to
     the user, from the feature genuinely not existing. `useAuthConfig` no
     longer throws (it would take the whole app down from the header), so this
     is the surface that says so. */
  if (isError) {
    return (
      <div className="p-6">
        {/* Strings reused from the catalogue rather than written fresh — all
            three are already translated in every locale. `actionIcon` because
            the default is a plus, which promises a new thing rather than
            another attempt at the same one. */}
        <EmptyState
          icon={AlertTriangle}
          title="Something went wrong"
          description="Reload the page to see the current state."
          actionLabel="Try again"
          actionIcon={RefreshCw}
          onAction={() => window.location.reload()}
        />
      </div>
    );
  }
  if (!isResolved) return <PageSkeleton />;
  if (!enabled) return <Navigate to="/" replace />;
  return <>{children}</>;
}
