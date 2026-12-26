// SPDX-License-Identifier: Apache-2.0

import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";

/**
 * A sentence holding compact figures ("1K ports"), its exact form ("1,000 ports") on hover and on
 * keyboard focus. Plain text when both read the same. A sentence cut on one line takes
 * `TruncatedText` and its `full` instead.
 */
export function ExactSentence({ text, exact }: { text: string; exact?: string }) {
  if (!exact || exact === text) return <>{text}</>;
  return (
    <Tip content={exact}>
      <span tabIndex={0} className={TIP_WRAP_FOCUS_RING} data-testid="ctem-exact-sentence">
        {text}
      </span>
    </Tip>
  );
}
