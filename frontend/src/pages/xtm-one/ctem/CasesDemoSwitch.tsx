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
 */
import { Badge } from "@/components/ui/badge";
import { filterPillClass } from "@/components/ui/filter-pill";
import { Switch } from "@/components/ui/switch";
import { useToolbarCompact } from "@/components/ui/toolbar-compact-context";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";

/** The URL parameter of the filter: `1` shows the demo cases. */
export const CASES_DEMO_PARAM = "c_demo";

/**
 * The "Demo" mark of a demo copy on its row and its board card (UX round 1 B1 on #3477): the copy
 * reads like its source otherwise, and acting on the wrong row acts on the live case. Null for a live case.
 */
export function CaseDemoBadge({ demo }: { demo?: boolean }) {
  const { t_i18n } = useFormatter();
  if (!demo) return null;
  return (
    <Badge variant="outline" className="shrink-0" data-testid="ctem-case-demo-badge">
      {t_i18n("Demo (case badge)")}
    </Badge>
  );
}

/**
 * The title of a case in the Fix column. The width cap (15rem, 22rem from 1280: #865, #1182) holds the
 * title AND the "Demo" mark together, the title shrinking inside it, so a demo copy with a long title
 * keeps the cell width of a live row and the table never scrolls at 1728 (UX round 2 B3 on #3477).
 */
export function CaseFixTitle({ title, demo }: { title: string; demo?: boolean }) {
  if (!demo) return <TruncatedText text={title} className="max-w-[15rem] min-[1280px]:max-w-[22rem] font-medium" />;
  return (
    <span
      className="flex min-w-0 max-w-[15rem] min-[1280px]:max-w-[22rem] items-center gap-2"
      data-testid="ctem-case-fix-title"
    >
      <TruncatedText text={title} className="min-w-0 flex-1 font-medium" />
      <CaseDemoBadge demo />
    </span>
  );
}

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
