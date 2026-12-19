// SPDX-License-Identifier: Apache-2.0

/**
 * Administration > Filigran Experience (#3594): the Enterprise Edition section,
 * which holds the license card (#3595), also kept on Settings > Platform, and
 * the XTM Hub section, which holds the XTM Hub card (#3599: the connection status
 * and its actions, not the card of Settings > Platform, which stays as it was,
 * #3596), where the Hub's Connect link lands an administrator (#3605). Owner: platform-core. Behind `FILIGRAN_EXPERIENCE`
 * (dev-docs/filigran-experience-feature-flag.md); remove the gate once announced.
 */
import { ListPageHeader } from "@/components/ui/list-page-header";
import { useScrollToHash } from "@/hooks/useScrollToHash";
import { useFormatter } from "@/i18n";
import { XTM_HUB_ANCHOR } from "@/lib/xtm-hub";
import { EnterpriseEditionCard } from "./settings/EnterpriseEditionCard";
import { XtmHubExperienceCard } from "./settings/XtmHubExperienceCard";
import { useXtmHubConnectLanding } from "./settings/useXtmHubConnectLanding";

export default function FiligranExperience() {
  const { t_i18n } = useFormatter();
  // `/filigran-experience#xtm-hub` (the home pill, the product switcher, ⌘K): bring the XTM Hub section into view.
  useScrollToHash(XTM_HUB_ANCHOR);
  // `/filigran-experience?connect=xtm-hub#xtm-hub` (the Hub's Connect link, #3605): the card opens the Authorize dialog, once.
  const landing = useXtmHubConnectLanding();
  return (
    <div className="space-y-6">
      <ListPageHeader
        title={t_i18n("Filigran Experience")}
        infoLabel={t_i18n("About Filigran Experience")}
        info={t_i18n("The Enterprise Edition license and the XTM Hub connection of this platform.")}
      />
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2" data-testid="filigran-experience">
        <EnterpriseEditionCard data-testid="filigran-experience.enterprise-edition" />
        <div className="min-w-0" data-testid="filigran-experience.xtm-hub">
          <XtmHubExperienceCard landing={landing} />
        </div>
      </div>
    </div>
  );
}
