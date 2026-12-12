// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Cases > Configuration (#5131, #5151, Sam 12 Dec 2026): how cases are opened and handled, in three tabs.
 * - Exposure policy: the prioritization and intelligence policies, the outside lens and the evidence health pass,
 *   moved from CTEM > Inventory (#1511), each card's own Edit for administrators.
 * - Risk: the risk appetite and costs and the reference rates, moved from Settings > Organization (#1975), edited
 *   with the whole profile form (version line, Draft, Edit), the same save path and the same profile versioning.
 * - Response (#5151): who owns a case (the owner routing and the default case owner), who decides it (the decision
 *   routing and its fallback) and how its tickets behave (the profile form's ticket behaviour card). The ticketing
 *   targets and the ticket routing of #5153 mount in the slot below the ticket behaviour.
 * Every person who sees Cases reads every tab; a non-administrator reads them only (no Edit, Draft, Save, Add or
 * delete rendered), the writes stay administrators only on the API.
 */
import { Navigate, useLocation } from "react-router-dom";
import { BackButton } from "@/components/ui/back-button";
import { DetailTabs } from "@/components/ui/detail-tabs";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { useAuth } from "@/hooks/useAuth";
import { useTabParam } from "@/hooks/useTabParam";
import { useFormatter } from "@/i18n";
import { CASES_CONFIGURATION_PATH, CASES_RESPONSE_PATH, CASES_RISK_PATH, PROFILE_TAB_LABELS, RESPONSE_TAB_CARDS, RISK_TAB_CARDS } from "@/lib/organization-profile-tabs";
import { OrganizationSection } from "@/pages/settings/OrganizationSection";
import { CaseRoutingCard } from "./ctem/CaseRoutingCard";
import { DecisionRoutingCard } from "./ctem/DecisionRoutingCard";
import { EXPOSURE_TAB_CARDS } from "./ctem/inventory-tabs";

export type CasesConfigurationTab = "exposure" | "risk" | "response";

/** The tabs, in order: Exposure policy is the bare path, Risk `/risk`, Response `/response` (English labels, translated by DetailTabs). */
export const CASES_CONFIGURATION_TABS = [
  { key: "exposure", label: "Exposure policy", to: CASES_CONFIGURATION_PATH, testId: "ctem-cases-configuration.tab-exposure" },
  { key: "risk", label: PROFILE_TAB_LABELS.risk, to: CASES_RISK_PATH, testId: "ctem-cases-configuration.tab-risk" },
  { key: "response", label: "Response", to: CASES_RESPONSE_PATH, testId: "ctem-cases-configuration.tab-response" },
] as const satisfies readonly { key: CasesConfigurationTab; label: string; to: string; testId: string }[];

/** The tab a path segment names; an unknown segment reads as the first tab. */
export function casesConfigurationTabOf(raw: string | null | undefined): CasesConfigurationTab {
  return raw === "risk" || raw === "response" ? raw : "exposure";
}

/**
 * The former Settings > Organization > Profile > Risk and response path (#1975): it lands on the Risk tab here, its
 * query (`?card=`) kept; a link to the ticket behaviour card (`?card=ticketing`) lands on Response (#5151). Routed
 * outside the administrators-only Settings routes, so any reader's old link works.
 */
export function RetiredRiskRedirect() {
  const { search } = useLocation();
  const card = new URLSearchParams(search).get("card");
  return <Navigate to={`${card === "ticketing" ? CASES_RESPONSE_PATH : CASES_RISK_PATH}${search}`} replace />;
}

export default function CtemCasesConfiguration() {
  const { t_i18n } = useFormatter();
  const [raw] = useTabParam<CasesConfigurationTab>("exposure");
  const tab = casesConfigurationTabOf(raw);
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
      ) : tab === "response" ? (
        <div className="space-y-4" data-testid="ctem-cases-configuration.panel-response">
          {/* Ownership (#4963, #5148): the owner routing steps and the default case owner, saved on their own. */}
          <CaseRoutingCard id="ctem-cases-configuration-ownership" />
          {/* Decision routing (#5151): every decision of a case goes to its owner, then the fallback chain. */}
          <DecisionRoutingCard id="ctem-cases-configuration-decision-routing" />
          {/* Ticket behaviour: the profile form's ticketing card, moved from Risk and response (#5151). */}
          <OrganizationSection key="response" embed={{ cards: RESPONSE_TAB_CARDS, readOnly: !isAdmin, header: true }} />
          {/* Slot for the ticketing targets and the ticket routing of #5153 (lane C): <TicketingTargetsSection />,
              anchor id `ticketing-targets`, mounted here by whichever of #5151 and #5153 merges second. */}
        </div>
      ) : (
        // Read for everyone; each card's Edit is drawn for administrators only (#1511).
        <OrganizationSection key="exposure" embed={{ cards: EXPOSURE_TAB_CARDS, readOnly: !isAdmin }} />
      )}
    </div>
  );
}
