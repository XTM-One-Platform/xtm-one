// SPDX-License-Identifier: Apache-2.0

/**
 * Administration > Filigran Experience (#3594): the Enterprise Edition section,
 * empty for now, and the XTM Hub section, which holds the platform's
 * registration card moved from Settings > Platform (#3596). Owner:
 * platform-core. Behind `FILIGRAN_EXPERIENCE`
 * (dev-docs/filigran-experience-feature-flag.md); remove the gate once announced.
 */
import { useEffect } from "react";
import { useLocation } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { SettingsCard } from "@/components/ui/settings-form";
import { useXtmHubRegistration } from "@/hooks/api/useXtmHubApi";
import { useFormatter } from "@/i18n";
import { safeExternalUrl } from "@/lib/utils";
import { XTM_HUB_ANCHOR, xtmHubUrl } from "@/lib/xtm-hub";
import { XtmHubRegistrationCard } from "./settings/XtmHubRegistrationCard";

export default function FiligranExperience() {
  const { t_i18n } = useFormatter();
  const { data: registration } = useXtmHubRegistration();
  // The registered XTM Hub, else the default one; an address that is not http(s) is never linked.
  const hubLink = safeExternalUrl(xtmHubUrl({ base_url: registration?.hub_url }, registration?.default_hub_url));
  // `/filigran-experience#xtm-hub` (the home pill, the product switcher, ⌘K): bring the XTM Hub section into view.
  const { hash } = useLocation();
  useEffect(() => {
    if (hash !== `#${XTM_HUB_ANCHOR}`) return;
    document.getElementById(XTM_HUB_ANCHOR)?.scrollIntoView?.({ behavior: "auto", block: "start" });
  }, [hash]);
  return (
    <div className="space-y-6">
      <ListPageHeader
        title={t_i18n("Filigran Experience")}
        infoLabel={t_i18n("About Filigran Experience")}
        info={t_i18n("The Enterprise Edition license and the XTM Hub connection of this platform.")}
      />
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2" data-testid="filigran-experience">
        <SettingsCard
          title={t_i18n("Enterprise Edition")}
          description={t_i18n("The Enterprise Edition license of this platform and what it unlocks.")}
          data-testid="filigran-experience.enterprise-edition"
        />
        <div className="min-w-0 space-y-3" data-testid="filigran-experience.xtm-hub">
          <XtmHubRegistrationCard />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="content-base text-default-secondary">
              {t_i18n("The XTM Hub is Filigran's marketplace and community for cybersecurity resources.")}
            </p>
            {hubLink && (
              <Button variant="outline" className="gap-1.5" asChild>
                <a href={hubLink} target="_blank" rel="noopener noreferrer">
                  {t_i18n("Open XTM Hub")} <Icon name="external-link" size={16} aria-hidden />
                </a>
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
