// SPDX-License-Identifier: Apache-2.0

/**
 * The one "Details" disclosure of the case page (#4805, UX round 1 on #4838, B3): a quiet toggle, closed by
 * default, and the panel it reveals under a left rule. Every phase section folds its secondary facts with it
 * (a gate's Details, the rest of a validation note), so they read
 * and behave the same.
 */
import { useId, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { useFormatter } from "@/i18n";
import { CaseIcon } from "./case-icons";

export function CaseDetailsDisclosure({
  children,
  label,
  hideLabel,
  toggleTestId,
  panelTestId,
}: {
  /** What the panel shows once open; drawn only while open. */
  children: ReactNode;
  /** What the toggle says closed and open, already translated; "Details" and "Hide details" by default. */
  label?: string;
  hideLabel?: string;
  toggleTestId?: string;
  panelTestId?: string;
}) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const panelId = useId();
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-7 gap-1 self-start px-1 text-default-secondary"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((value) => !value)}
        data-testid={toggleTestId}
      >
        <CaseIcon name={open ? "chevron-up" : "chevron-down"} />
        {open ? (hideLabel ?? t_i18n("Hide details")) : (label ?? t_i18n("Details"))}
      </Button>
      {open && (
        <div id={panelId} className="flex min-w-0 flex-col gap-2 border-l-2 border-elevation-subtle pl-3" data-testid={panelTestId}>
          {children}
        </div>
      )}
    </div>
  );
}
