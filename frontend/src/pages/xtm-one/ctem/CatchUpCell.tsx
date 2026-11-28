// SPDX-License-Identifier: Apache-2.0

/**
 * The Waits on cell of a New case in the CTEM loop's catch-up backlog (#2811):
 * its queued place, or the asks-spent warning, cut to the column with the
 * estimated pass and the order rule on hover and focus. Inside a routed row the
 * row is the one tab stop (#12070): the trigger adds none of its own there.
 */
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { cn } from "@/lib/utils";
import type { CaseCatchUp } from "./case-catch-up";

export function CatchUpCell({ reading, label, hint }: { reading: CaseCatchUp; label: string; hint: string | null }) {
  const tabIndex = useTriggerTabIndex();
  const spent = reading.kind === "spent";
  return (
    <Tip content={hint}>
      <span
        tabIndex={tabIndex}
        className={cn("block max-w-[14rem]", TIP_WRAP_FOCUS_RING, spent && "text-feedback-warning-primary")}
        data-testid={spent ? "ctem-case-waits-on-spent" : "ctem-case-waits-on-queued"}
      >
        <span className="block truncate">{label}</span>
      </span>
    </Tip>
  );
}
