// SPDX-License-Identifier: Apache-2.0

/**
 * Administration > Filigran Experience (#3594): the Enterprise Edition and XTM
 * Hub sections, laid out as in OpenCTI's Filigran Experience screen. Behind
 * the `FILIGRAN_EXPERIENCE` flag (the route is gated in `App.tsx`, the nav
 * entry listed only while it is on). Both sections are empty for now: no data
 * is read yet, later chunks fill them.
 */
import { ListPageHeader } from "@/components/ui/list-page-header";
import { SettingsCard } from "@/components/ui/settings-form";
import { useFormatter } from "@/i18n";

export default function FiligranExperience() {
  const { t_i18n } = useFormatter();
  return (
    <div className="space-y-6">
      <ListPageHeader
        title={t_i18n("Filigran Experience")}
        infoLabel={t_i18n("About Filigran Experience")}
        info={t_i18n("The Enterprise Edition licence and the XTM Hub connection of this platform.")}
      />
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2" data-testid="filigran-experience">
        <SettingsCard
          title={t_i18n("Enterprise Edition")}
          description={t_i18n("The Enterprise Edition licence of this platform and what it unlocks.")}
          data-testid="filigran-experience.enterprise-edition"
        />
        <SettingsCard
          title={t_i18n("XTM Hub")}
          description={t_i18n("The connection of this platform to XTM Hub.")}
          data-testid="filigran-experience.xtm-hub"
        />
      </div>
    </div>
  );
}
