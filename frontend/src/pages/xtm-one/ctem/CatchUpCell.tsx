// SPDX-License-Identifier: Apache-2.0

/**
 * The Waits on cell of a New case in the CTEM loop's catch-up backlog (#2811):
 * its queued place, or the asks-spent warning, cut to the column with the full
 * label, the estimated pass and the order rule on hover and focus. Inside a
 * routed row the row is the one tab stop (#12070): the trigger adds none of its
 * own there.
 *
 * The span never sizes the column (UX round 1 on #2814, B1): `w-0 min-w-full`
 * gives it no intrinsic width, so the column keeps the width its header and the
 * other rows give it and the label is cut inside it, adding no table scroll.
 */
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { cn } from "@/lib/utils";
import type { CaseCatchUp } from "./case-catch-up";

export function CatchUpCell({ reading, label, hint }: { reading: CaseCatchUp; label: string; hint: string | null }) {
  const tabIndex = useTriggerTabIndex();
  const spent = reading.kind === "spent";
  // The tooltip leads with the full label the cell may cut, then why (UX round 1 on #2814, B2).
  const content = (
    <span className="flex flex-col gap-1" data-testid="ctem-case-waits-on-tip">
      <span className="font-medium">{label}</span>
      {hint ? <span>{hint}</span> : null}
    </span>
  );
  return (
    <Tip content={content}>
      <span
        tabIndex={tabIndex}
        className={cn("block w-0 min-w-full max-w-[14rem]", TIP_WRAP_FOCUS_RING, spent && "text-feedback-warning-primary")}
        data-testid={spent ? "ctem-case-waits-on-spent" : "ctem-case-waits-on-queued"}
      >
        <span className="block truncate">{label}</span>
      </span>
    </Tip>
  );
}
