// SPDX-License-Identifier: Apache-2.0

import { useAuth } from "@/hooks/useAuth";
import { ctemMayDecide } from "@/lib/ctem-access";

/**
 * The CTEM rights of the person signed in (#5130), from `/me`:
 * - `decide`: acts on cases and system signals (an administrator or a CTEM decide member). A CTEM viewer gets no case
 *   action; the server refuses them anyway (`ctem_access.refusal(write=True)`).
 * - `configure`: changes the signals configuration (sources, routes, paths, destinations): administrators only. Every
 *   CTEM right reads it, so a viewer sees the same pages without their edit controls.
 * Both stay false until `/me` answers (useAuth's `isAdmin` is false while loading).
 */
export function useCtemRights(): { decide: boolean; configure: boolean } {
  const { user, isAdmin } = useAuth();
  return { decide: ctemMayDecide(user, isAdmin), configure: isAdmin };
}
