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
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { useFormatter } from "@/i18n";

export function PageConfigurationButton({ to, testId, status }: { to: string; testId: string; status?: ReactNode }) {
  const { t_i18n } = useFormatter();
  return (
    <Button variant="secondary" className="gap-1.5" asChild>
      <Link to={to} data-testid={testId}>
        <Icon name="settings" size={16} aria-hidden /> {t_i18n("Configuration")}
        {status}
      </Link>
    </Button>
  );
}
