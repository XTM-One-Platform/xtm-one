// SPDX-License-Identifier: Apache-2.0

import { useAiLockReason } from "@/hooks/useAiLockReason";

/**
 * Whether no fleet can run on this platform (Community Edition, or AI switched off for everyone): a case is then
 * worked by people alone, so no screen says that a fleet or a check is missing (#7345). AI off for the reader's
 * group alone does not count: the fleet still runs the case for the others.
 */
export function useLoopOff(): boolean {
  const lock = useAiLockReason();
  return lock === "ai_off" || lock === "unlicensed";
}
