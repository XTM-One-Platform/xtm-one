// SPDX-License-Identifier: Apache-2.0

/**
 * The basket filter panel of the Software and Asset groups tabs of CTEM > Inventory (#5261, Sam 13 Dec 2026: "in
 * software and in asset group we need the same layout with the left basket style filters"). The same aside, groups,
 * counts and Filters button as the Assets tab (#1501): one flat list of checkboxes per facet, each value with the
 * server's count given the search and the other picks, the selection in the URL (`<prefix>f_<facet>`), the keys the
 * table reads. Beside the table where both fit, behind a Filters button of the toolbar below that width.
 */
import { useState, type ReactNode } from "react";
import { useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { TOOLBAR_CONTROL_HEIGHT } from "@/components/ui/data-table";
import { Dialog, DialogBody, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FacetCheckbox, FacetGroup, FacetSidebar } from "@/components/ui/facet-sidebar";
import type { AssetFacetValue } from "@/hooks/api/useInventoryApi";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import { clearFacetParams, toggleFacetParam } from "./AssetFacetSidebar";
import { orderFacetValues } from "./inventory";

/** One facet of the panel: its URL key, its heading (an i18n key) and how a value reads. */
export interface ListFacet {
  key: string;
  label: string;
  /** The words of one stored value. */
  valueLabel: (value: string) => string;
  /** A mark drawn before the value (a source's logo). */
  leading?: (value: string) => ReactNode;
}

/** A facet's values with the picked ones the counts no longer hold kept at 0, so a pick can always be undone. */
export function withPickedValues(values: readonly AssetFacetValue[], picked: readonly string[]): AssetFacetValue[] {
  const known = new Set(values.map((v) => v.value));
  return [...values, ...picked.filter((p) => !known.has(p)).map((value) => ({ value, count: 0 }))];
}

/** How many values are picked across the facets, the badge of the Filters button. */
export function pickedValueCount(facets: readonly ListFacet[], picked: Record<string, readonly string[]>): number {
  return facets.reduce((total, facet) => total + (picked[facet.key]?.length ?? 0), 0);
}

interface PanelProps {
  facets: readonly ListFacet[];
  counts: Record<string, AssetFacetValue[]> | undefined;
  picked: Record<string, string[]>;
  prefix: string;
  testId: string;
}

export function ListFacetSidebar({ facets, counts, picked, prefix, testId, fitBeside = false, panel = false }: PanelProps & { fitBeside?: boolean; panel?: boolean }) {
  const { t_i18n } = useFormatter();
  const [, setSearchParams] = useSearchParams();
  const toggle = (facet: string, value: string) => setSearchParams((prev) => toggleFacetParam(prev, prefix, facet, value), { replace: true });
  const clear = (keys: readonly string[]) => setSearchParams((prev) => clearFacetParams(prev, prefix, keys), { replace: true });
  const keys = facets.map((f) => f.key);
  const hasFilters = facets.some((f) => (picked[f.key] ?? []).length > 0);
  return (
    <FacetSidebar hasFilters={hasFilters} onClearAll={() => clear(keys)} testId={testId} fitBeside={fitBeside} panel={panel}>
      {facets.map((facet, index) => {
        const chosen = picked[facet.key] ?? [];
        const values = orderFacetValues(facet.key, withPickedValues(counts?.[facet.key] ?? [], chosen), facet.valueLabel);
        if (values.length === 0) return null;
        return (
          <FacetGroup
            key={facet.key}
            label={t_i18n(facet.label)}
            divided={index > 0}
            testId={`${testId}-${facet.key}`}
            onClear={chosen.length > 0 ? () => clear([facet.key]) : undefined}
          >
            {values.map(({ value, count }) => (
              <FacetCheckbox
                key={value}
                checked={chosen.includes(value)}
                count={count}
                label={facet.valueLabel(value)}
                leading={facet.leading?.(value)}
                onToggle={() => toggle(facet.key, value)}
              />
            ))}
          </FacetGroup>
        );
      })}
    </FacetSidebar>
  );
}

/** The same facets behind a Filters button of the table's toolbar, for a window too narrow to draw them beside. */
export function ListFacetsButton(props: PanelProps) {
  const { t_i18n, intl } = useFormatter();
  const [open, setOpen] = useState(false);
  const count = pickedValueCount(props.facets, props.picked);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <Button
        variant="secondary"
        size="sm"
        className={cn(TOOLBAR_CONTROL_HEIGHT, "gap-1.5")}
        aria-haspopup="dialog"
        onClick={() => setOpen(true)}
        data-testid={`${props.testId}-button`}
      >
        <Icon name="sliders-horizontal" size={16} aria-hidden />
        <span>{t_i18n("Filters")}</span>
        {count > 0 && (
          <span className="rounded-sm bg-elevation-hover px-1.5 py-px content-compact tabular-nums">{formatCount(intl.locale, count)}</span>
        )}
      </Button>
      <DialogContent size="sm" aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{t_i18n("Filters")}</DialogTitle>
        </DialogHeader>
        <DialogBody>
          <ListFacetSidebar {...props} panel />
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
