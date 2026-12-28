// SPDX-License-Identifier: Apache-2.0

import { CompactFigure } from "@/components/ui/compact-figure";
import { useFormatter } from "@/i18n";
import { exactCount, formatCount } from "@/lib/number-format";

/** A number of webhook calls: compact, the exact one on hover. */
export function CallCount({ value }: { value: number }) {
  const { locale } = useFormatter();
  return <CompactFigure exact={exactCount(locale, value)}>{formatCount(locale, value)}</CompactFigure>;
}
