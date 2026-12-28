// SPDX-License-Identifier: Apache-2.0

/**
 * The time range pill of a records table's toolbar: a preset or a From / To day.
 * The page keeps the range (`readDateRange` / `writeDateRange` of `lib/date-range.ts`)
 * and passes the pill as the table's `filterPills`, counted by `externalFilterCount`.
 */
import { useId, useRef, useState } from "react";
import { DateRangeFilter } from "@/components/ui/date-range-filter";
import { FilterPillPanel, FilterPillTrigger, isInsideFloatingPicker, useFilterPopover } from "@/components/ui/filter-pill";
import { useFormatter } from "@/i18n";
import { type DateRange, hasDateRange } from "@/lib/date-range";

export function TimeRangePill({ value, onChange, testId }: { value: DateRange; onChange: (next: DateRange) => void; testId?: string }) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const panelId = useId();
  useFilterPopover(rootRef, open, setOpen, isInsideFloatingPicker);
  return (
    <div ref={rootRef} className="relative shrink-0" data-testid={testId}>
      <FilterPillTrigger
        label={t_i18n("Time range")}
        open={open}
        count={hasDateRange(value) ? 1 : 0}
        aria-controls={open ? panelId : undefined}
        onClick={() => setOpen((v) => !v)}
      />
      {open && (
        <FilterPillPanel id={panelId} role="group" aria-label={t_i18n("Time range")} className="w-auto p-3">
          <DateRangeFilter value={value} onChange={onChange} stacked />
        </FilterPillPanel>
      )}
    </div>
  );
}
