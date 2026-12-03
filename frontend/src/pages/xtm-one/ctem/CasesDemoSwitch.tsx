// SPDX-License-Identifier: Apache-2.0

/**
 * The administrator filter that shows the demo copies of cases (#3475,
 * dev-docs/ctem-cases.md "Demo cases"). A demo case is a copy made by
 * `clone_ctem_case` for a recorded walkthrough: outside the loop, in no count,
 * hidden from the list and the board until this filter is on. The value is in
 * the URL (`?c_demo=1`) so a link keeps it.
 *
 * The same discreet control as the case opening switch (Sam, 24 Nov 2026):
 * administrators only, in the table toolbar at the 32 px of Group by and Views;
 * in a compact toolbar it drops its visible label and keeps its accessible name.
 *
 * A demo copy carries no mark on its row, its board card or its page (#3528, Sam,
 * 3 Dec 2026): on screen it reads exactly like production; the flag stays backend-only.
 */
import { filterPillClass } from "@/components/ui/filter-pill";
import { Switch } from "@/components/ui/switch";
import { useToolbarCompact } from "@/components/ui/toolbar-compact-context";
import { Tip } from "@/components/ui/tooltip";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";

/** The URL parameter of the filter: `1` shows the demo cases. */
export const CASES_DEMO_PARAM = "c_demo";

/** Whether the URL asks for the demo cases (pure). */
export function readShowDemo(value: string | null | undefined): boolean {
  return value === "1";
}

export function CasesDemoSwitch({
  checked,
  onChange,
  testId = "ctem-cases-demo",
}: {
  checked: boolean;
  onChange: (on: boolean) => void;
  testId?: string;
}) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const compact = useToolbarCompact();
  if (!isAdmin) return null;
  const id = `${testId}-switch`;
  const label = t_i18n("Show demo cases");
  const state = t_i18n("Demo copies are outside the loop and in no count");
  const tip = compact ? t_i18n("Show demo cases: {state}", { state }) : state;
  return (
    <Tip content={tip}>
      <label
        htmlFor={id}
        className={filterPillClass(checked, "cursor-pointer whitespace-nowrap")}
        data-testid={testId}
        data-compact={compact ? "true" : undefined}
      >
        <Switch id={id} aria-label={compact ? label : undefined} checked={checked} onCheckedChange={onChange} />
        {!compact && label}
      </label>
    </Tip>
  );
}
