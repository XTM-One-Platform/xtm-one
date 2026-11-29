// SPDX-License-Identifier: Apache-2.0

/**
 * A decision opened on the CTEM case page itself (#3021, Sam 29 Nov 2026: "Open
 * the decision" never leaves the case). The page mounts the provider once; every
 * "Open the decision" of the page (the gate record, the "Waits for a decision"
 * line, the Worked-by card) opens the work item in `WorkItemDetailDialog` over
 * the case, and closing it returns to the case where the reader was. The open
 * item lives in the page's own URL (`decision`), so Back closes it and a link
 * reopens it, and the route stays the case page. A waiting gate whose card
 * renders on the page is still answered on that card: the dialog opens the
 * decision record. Outside a case page (no provider) the callers keep their
 * link to the Work items screen.
 */
import { createContext, useCallback, useContext, useMemo, type ReactNode } from "react";
import { useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { WorkItemDetailDialog } from "@/components/work-items/WorkItemDetailDialog";
import { useAuth } from "@/hooks/useAuth";
import { mayAnswerCaseGate } from "@/lib/ctem-access";
import type { WorkItem } from "@/types";

/** The query parameter of the case page that holds the decision open over it. */
const CASE_DECISION_PARAM = "decision";

const CaseDecisionContext = createContext<((workItemId: string) => void) | null>(null);

/** Opens a decision over the case page; null outside one, where the caller links to the Work items screen. */
export function useOpenCaseDecision(): ((workItemId: string) => void) | null {
  return useContext(CaseDecisionContext);
}

export function CaseDecisionDialogProvider({ caseId, children }: { caseId: string; children: ReactNode }) {
  const [params, setParams] = useSearchParams();
  const qc = useQueryClient();
  const { user, isAdmin } = useAuth();
  const openId = params.get(CASE_DECISION_PARAM) || null;
  const write = useCallback(
    (value: string | null) =>
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (value) next.set(CASE_DECISION_PARAM, value);
          else next.delete(CASE_DECISION_PARAM);
          return next;
        },
        // The case keeps its scroll: the dialog opens and closes over it.
        { preventScrollReset: true },
      ),
    [setParams],
  );
  const open = useCallback((workItemId: string) => write(workItemId), [write]);
  const close = useCallback(() => {
    write(null);
    // An answer given in the dialog moves the case: read it again.
    void qc.invalidateQueries({ queryKey: ["ctem-cases", "case", caseId] });
    void qc.invalidateQueries({ queryKey: ["ctem-cases", "runs", caseId] });
  }, [write, qc, caseId]);
  // The same right to answer as the gate's card on the page (CaseGateDecision); the server checks it again.
  const actionsFor = useCallback((item: WorkItem) => ({ answer: mayAnswerCaseGate(item, user, Boolean(isAdmin)) }), [user, isAdmin]);
  const value = useMemo(() => open, [open]);
  return (
    <CaseDecisionContext.Provider value={value}>
      {children}
      <WorkItemDetailDialog itemId={openId} onClose={close} actionsFor={actionsFor} inCase />
    </CaseDecisionContext.Provider>
  );
}
