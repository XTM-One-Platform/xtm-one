// SPDX-License-Identifier: Apache-2.0

import { useNavigate } from "react-router-dom";
import { readAcceptedRiskOfCase } from "@/hooks/api/useCtemAcceptedRisksApi";
import { ACCEPTED_RISKS_PATH, acceptedRiskPath } from "@/lib/organization-profile-tabs";

/** Opens the accepted risk of a case (#6744), asked from the confirmation of an acceptance; the list when it is not there yet. */
export function useOpenAcceptedRisk(): (caseId: string | null) => void {
  const navigate = useNavigate();
  return (caseId) => {
    const found = caseId ? readAcceptedRiskOfCase(caseId).catch(() => null) : Promise.resolve(null);
    void found.then((risk) => navigate(risk ? acceptedRiskPath(risk.id) : ACCEPTED_RISKS_PATH));
  };
}
