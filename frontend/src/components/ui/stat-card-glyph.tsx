// SPDX-License-Identifier: Apache-2.0

import { Icon, type IconName } from "@filigran/design-system";
import type { ComponentProps } from "react";
import type { StatCard } from "@/components/ui/stat-card";

/** A design-system glyph shaped as the icon a StatCard takes: one cast, so a change to the
 *  card's icon type is one edit. */
export function statCardGlyph(name: IconName): ComponentProps<typeof StatCard>["icon"] {
  return (({ className }: { className?: string }) => <Icon name={name} size={16} className={className} aria-hidden />) as unknown as ComponentProps<
    typeof StatCard
  >["icon"];
}
