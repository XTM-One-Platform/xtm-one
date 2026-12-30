// SPDX-License-Identifier: Apache-2.0

import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useNumberFormat } from "@/hooks/useNumberFormat";

/**
 * One count inside a text: compact, its exact value on hover and on keyboard focus (#7323).
 * A count the compact form does not change is plain text, never a tab stop. Not for a button-role
 * card or row, which would nest a focusable element: there the control itself carries the exact value.
 */
export function ExactCount({ value }: { value: number }) {
  const { count, exactCount } = useNumberFormat();
  const shown = count(value);
  const exact = exactCount(value);
  if (shown === exact) return <>{shown}</>;
  return (
    <Tip content={exact}>
      <span tabIndex={0} className={TIP_WRAP_FOCUS_RING} data-testid="exact-count">
        {shown}
      </span>
    </Tip>
  );
}
