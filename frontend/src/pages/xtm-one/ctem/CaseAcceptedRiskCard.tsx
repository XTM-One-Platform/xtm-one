// SPDX-License-Identifier: Apache-2.0

/**
 * The accepted risk of a case, on its page (#6744): the reason, the end date the ledger stores, a link to the risk and
 * the actions of its own page in one menu. The reason keeps its button: it is what a person corrects most (#6126).
 */
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { useAcceptedRisk, useAcceptedRiskOfCase } from "@/hooks/api/useCtemAcceptedRisksApi";
import type { CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { acceptedRiskPath } from "@/lib/organization-profile-tabs";
import { AcceptedRiskActions } from "./AcceptedRiskActions";
import { CASE_STATE_LABEL } from "./cases-shared";

export function CaseAcceptedRiskCard({ kase, onEditReason }: { kase: Pick<CtemCaseDetail, "id" | "accepted_reason" | "accepted_until">; onEditReason?: () => void }) {
  const { t_i18n, intl } = useFormatter();
  const { data: entry } = useAcceptedRiskOfCase(kase.id, true);
  const { data: risk } = useAcceptedRisk(entry?.id);
  const until = kase.accepted_until ? t_i18n("Expires on {date}", { date: formatEndDay(intl, kase.accepted_until) }) : t_i18n("No end date");
  return (
    <Card data-testid="ctem-case-accepted-risk">
      <CardContent className="space-y-1 p-4 content-base">
        <div className="flex items-center justify-between gap-2">
          <div className="font-medium">{t_i18n(CASE_STATE_LABEL.accepted_risk)}</div>
          <div className="flex items-center gap-2">
            {onEditReason && (
              <Button variant="outline" size="sm" data-testid="ctem-case-edit-accepted-reason" onClick={onEditReason}>
                {t_i18n("Edit reason")}
              </Button>
            )}
            {risk && <AcceptedRiskActions risk={risk} menuOnly />}
          </div>
        </div>
        {kase.accepted_reason && <div className="text-default-secondary">{kase.accepted_reason}</div>}
        <div className="text-default-secondary">{until}</div>
        {entry && (
          <Link to={acceptedRiskPath(entry.id)} className="inline-block text-accent hover:underline" data-testid="ctem-case-open-accepted-risk">
            {t_i18n("Open the accepted risk")}
          </Link>
        )}
      </CardContent>
    </Card>
  );
}
