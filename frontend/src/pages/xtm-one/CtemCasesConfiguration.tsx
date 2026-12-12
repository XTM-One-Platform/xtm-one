// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Cases > Configuration (#5131, Sam 12 Dec 2026): how cases are opened and handled, in two tabs.
 * - Exposure policy: the prioritization and intelligence policies, the outside lens and the evidence health pass,
 *   moved from CTEM > Inventory (#1511), each card's own Edit for administrators.
 * - Risk and response: the risk appetite and costs, the CTEM case sync, the reference rates and the case owner
 *   routing, moved from Settings > Organization (#1975), edited with the whole profile form (version line, Draft,
 *   Edit), the same save path and the same profile versioning.
 * Every person who sees Cases reads both tabs; a non-administrator reads them only (no Edit, Draft, Save, Add or
 * delete rendered), the writes stay administrators only on the API.
 */
import { Navigate, useLocation } from "react-router-dom";
import { BackButton } from "@/components/ui/back-button";
import { DetailTabs } from "@/components/ui/detail-tabs";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { useAuth } from "@/hooks/useAuth";
import { useTabParam } from "@/hooks/useTabParam";
import { useFormatter } from "@/i18n";
import { CASES_CONFIGURATION_PATH, CASES_RISK_PATH, PROFILE_TAB_LABELS, RISK_TAB_CARDS } from "@/lib/organization-profile-tabs";
import { OrganizationSection } from "@/pages/settings/OrganizationSection";
import { EXPOSURE_TAB_CARDS } from "./ctem/inventory-tabs";

export type CasesConfigurationTab = "exposure" | "risk";

/** The tabs, in order: Exposure policy is the bare path, Risk and response `/risk` (English labels, translated by DetailTabs). */
export const CASES_CONFIGURATION_TABS = [
  { key: "exposure", label: "Exposure policy", to: CASES_CONFIGURATION_PATH, testId: "ctem-cases-configuration.tab-exposure" },
  { key: "risk", label: PROFILE_TAB_LABELS.risk, to: CASES_RISK_PATH, testId: "ctem-cases-configuration.tab-risk" },
] as const satisfies readonly { key: CasesConfigurationTab; label: string; to: string; testId: string }[];

/**
 * The former Settings > Organization > Profile > Risk and response path (#1975): it lands on the Risk and response tab
 * here, its query (`?card=`) kept. Routed outside the administrators-only Settings routes, so any reader's old link works.
 */
export function RetiredRiskRedirect() {
  const { search } = useLocation();
  return <Navigate to={`${CASES_RISK_PATH}${search}`} replace />;
}

export default function CtemCasesConfiguration() {
  const { t_i18n } = useFormatter();
  const [raw] = useTabParam<CasesConfigurationTab>("exposure");
  // An unknown segment reads as the first tab.
  const tab: CasesConfigurationTab = raw === "risk" ? "risk" : "exposure";
  const { isAdmin } = useAuth();
  return (
    <div className="space-y-4" data-testid="ctem-cases-configuration">
      <BackButton to="/ctem/cases" label="Back to Cases" />
      <ListPageHeader
        title={t_i18n("Configuration")}
        info={t_i18n("How cases are prioritized, routed and synced with your ticketing. Every person who sees Cases reads it; administrators edit it.")}
        infoLabel={t_i18n("About the cases configuration")}
      />
      <DetailTabs<CasesConfigurationTab>
        ariaLabel={t_i18n("Cases configuration sections")}
        active={tab}
        tabs={CASES_CONFIGURATION_TABS.map((item) => ({ ...item }))}
        testId="ctem-cases-configuration.tabs"
      />
      {tab === "risk" ? (
        // The profile form's own tab (#5131): the header with the version line, Draft and Edit for administrators.
        <OrganizationSection key="risk" embed={{ cards: RISK_TAB_CARDS, readOnly: !isAdmin, header: true }} />
      ) : (
        // Read for everyone; each card's Edit is drawn for administrators only (#1511).
        <OrganizationSection key="exposure" embed={{ cards: EXPOSURE_TAB_CARDS, readOnly: !isAdmin }} />
      )}
    </div>
  );
}
