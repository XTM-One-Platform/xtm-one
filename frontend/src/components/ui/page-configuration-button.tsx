// SPDX-License-Identifier: Apache-2.0

/**
 * PageConfigurationButton -- the one "Configuration" action of a list page header (#5131, UX r1 B4 on #5142).
 *
 * CTEM > Cases, Inventory and Signals open their configuration page from the same secondary button top right:
 * the settings icon, the label, the design system Button's secondary variant, drawn as a link so the page can be
 * opened in a new tab. Signals adds its status dot through `status`. No page draws its own copy:
 * `src/no-inline-configuration-button.test.ts` fails on a page under src/pages that does.
 */

import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Icon, type IconName } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { useFormatter } from "@/i18n";

export function PageConfigurationButton({ to, testId, status }: { to: string; testId: string; status?: ReactNode }) {
  const { t_i18n } = useFormatter();
  return <PageHeaderLinkButton to={to} testId={testId} icon="settings" label={t_i18n("Configuration")} status={status} />;
}

/** A sub page of a list page, opened from its header beside Configuration (the accepted risks of Cases, #6744); `label` is translated. */
export function PageHeaderLinkButton({ to, testId, icon, label, status }: { to: string; testId: string; icon: IconName; label: string; status?: ReactNode }) {
  return (
    <Button variant="secondary" className="gap-1.5" asChild>
      <Link to={to} data-testid={testId}>
        <Icon name={icon} size={16} aria-hidden /> {label}
        {status}
      </Link>
    </Button>
  );
}
