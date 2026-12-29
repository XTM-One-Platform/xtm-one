// SPDX-License-Identifier: Apache-2.0

import { CompactFigure } from "@/components/ui/compact-figure";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { exactCount, formatCount } from "@/lib/number-format";

/** A number of webhook calls: compact, the exact one on hover. */
export function CallCount({ value }: { value: number }) {
  const { locale } = useFormatter();
  return <CompactFigure exact={exactCount(locale, value)}>{formatCount(locale, value)}</CompactFigure>;
}

/** The calls of a row in its dialog, in the words of *write*: compact, the exact number on hover and on keyboard focus. */
export function CallCountText({ value, write = (shown) => shown }: { value: number; write?: (shown: string) => string }) {
  const { locale } = useFormatter();
  const text = write(formatCount(locale, value));
  const exact = write(exactCount(locale, value));
  if (exact === text) return <>{text}</>;
  return (
    <Tip content={exact}>
      <span tabIndex={0} className={TIP_WRAP_FOCUS_RING} data-testid="webhook-call-count">
        {text}
      </span>
    </Tip>
  );
}
