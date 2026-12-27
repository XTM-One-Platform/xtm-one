// SPDX-License-Identifier: Apache-2.0

/**
 * "Group by" of the CTEM Cases list (#1176): a toolbar pill like Columns, its
 * panel a single choice (No grouping, Owner, State, Priority, Fix family). The
 * pill is accented while a grouping is on and names it.
 */
import { useRef, useState } from "react";
import { Icon } from "@filigran/design-system";
import { FilterPillPanel, FilterPillTrigger, useFilterPopover } from "@/components/ui/filter-pill";
import { useFormatter } from "@/i18n";
import { CASE_GROUP_BYS, CASE_GROUP_BY_LABEL, type CaseGroupBy } from "./cases-grouping";

/** The pill's glyph, from the design system. */
const GroupGlyph = ({ className }: { className?: string }) => <Icon name="list-tree" size={16} className={className ?? "size-3"} />;

/** The pill of any list: its keys in order, the first one "none", and their English labels. */
export function GroupByPill<Key extends string>({
  keys,
  labels,
  value,
  onChange,
  testId,
}: {
  keys: readonly Key[];
  labels: Record<Key, string>;
  value: Key;
  onChange: (next: Key) => void;
  testId: string;
}) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useFilterPopover(ref, open, setOpen);
  const label = t_i18n("Group by");
  return (
    <div ref={ref} className="relative" data-testid={testId}>
      <FilterPillTrigger
        icon={GroupGlyph}
        label={value === "none" ? label : t_i18n("Group by: {group}", { group: t_i18n(labels[value]) })}
        open={open}
        active={value !== "none"}
        className="h-8"
        onClick={() => setOpen(!open)}
      />
      {open && (
        <FilterPillPanel role="radiogroup" aria-label={label} className="w-56 p-1">
          {keys.map((key) => {
            const checked = key === value;
            return (
              <button
                type="button"
                role="radio"
                aria-checked={checked}
                key={key}
                data-testid={`${testId}-${key}`}
                onClick={() => {
                  onChange(key);
                  setOpen(false);
                }}
                className="flex w-full items-center gap-2 rounded-sm px-2.5 py-1.5 text-left content-compact hover:bg-elevation-hover"
              >
                <span className="min-w-0 flex-1 truncate">{t_i18n(labels[key])}</span>
                {checked && <Icon name="check" size={16} className="size-3.5 shrink-0" aria-hidden />}
              </button>
            );
          })}
        </FilterPillPanel>
      )}
    </div>
  );
}

export function CasesGroupByPill({ value, onChange }: { value: CaseGroupBy; onChange: (next: CaseGroupBy) => void }) {
  return <GroupByPill keys={CASE_GROUP_BYS} labels={CASE_GROUP_BY_LABEL} value={value} onChange={onChange} testId="ctem-cases-group-by" />;
}
