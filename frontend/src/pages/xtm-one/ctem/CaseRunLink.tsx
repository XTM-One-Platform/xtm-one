// SPDX-License-Identifier: Apache-2.0

/**
 * The one "Open the run" link of the case page (#4954 UX round 1, B1 and B3): the run page opens
 * with "Back to Case". The case event dialog and the Scoping section draw this component, never a
 * copy of its markup. A run id that is not a full UUID (the 8-character form a scoping note may
 * name) draws nothing: the run page could not open it.
 */
import { Link as RouterLink } from "react-router-dom";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { CaseIcon } from "./case-icons";
import { UUID } from "./note-references";

interface CaseRunLinkProps {
  /** The run to open; a missing or short id draws no link. */
  runId: string | null | undefined;
  /** Where the run page goes back to (the case page). */
  backTo: string;
  testId: string;
  className?: string;
}

/** The run page path of *runId*, or null when the id is not a full run UUID. */
export function caseRunHref(runId: string | null | undefined): string | null {
  return runId && UUID.test(runId) ? `/operations/executions/${runId}` : null;
}

export function CaseRunLink({ runId, backTo, testId, className }: CaseRunLinkProps) {
  const { t_i18n } = useFormatter();
  const to = caseRunHref(runId);
  if (!to) return null;
  return (
    <RouterLink
      to={to}
      state={{ backTo, backLabel: "Back to Case" }}
      className={cn("inline-flex items-center gap-1.5 font-medium text-accent hover:underline", className)}
      data-testid={testId}
    >
      <CaseIcon name="external-link" />
      {t_i18n("Open the run")}
    </RouterLink>
  );
}
