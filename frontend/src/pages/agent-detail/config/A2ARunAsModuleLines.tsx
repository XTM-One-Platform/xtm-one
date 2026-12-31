/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/** The modules a partner's task gets nothing from, for the user it runs as
 *  (#7507): on the identity row, and in the dialog before the choice is saved.
 *  A module that did not answer is not named: only a clear "no account" is. */

import type { ReactNode } from "react";
import { Icon } from "@filigran/design-system";
import type { A2ARunAsModules } from "@/hooks/api/useA2AApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";

/** One thing to know about the user external work runs as, inside its card: no box of its own. */
export function A2AWarningLine({ children, "data-testid": testId }: { children: ReactNode; "data-testid"?: string }) {
  return (
    <p className="flex items-start gap-1.5 text-default-primary" data-testid={testId}>
      <Icon name="triangle-alert" className="mt-0.5 h-3.5 w-3.5 shrink-0 text-feedback-warning-primary" aria-hidden />
      <span className="min-w-0 break-words">{children}</span>
    </p>
  );
}

export function A2ARunAsModuleLines({
  modules,
  failed = false,
  besideField = false,
}: {
  modules: A2ARunAsModules | undefined;
  failed?: boolean;
  /** Under the field that chooses the user: what blocks the choice is that field's error, never said twice. */
  besideField?: boolean;
}) {
  const { t_i18n, locale } = useFormatter();
  if (failed) {
    return <p>{t_i18n("This user's access to the modules could not be checked.")}</p>;
  }
  const refused = modules?.without_account ?? [];
  const notConnected = (modules?.not_connected ?? []).filter((name) => !besideField || !modules?.blocking.includes(name));
  if (refused.length === 0 && notConnected.length === 0) return null;
  return (
    <div className="space-y-1" data-testid="a2a-run-as-modules">
      {refused.length > 0 && (
        <A2AWarningLine>{t_i18n("No account in {modules} for this user: partner tasks get nothing from there.", { modules: formatList(refused, locale) })}</A2AWarningLine>
      )}
      {notConnected.length > 0 && (
        <A2AWarningLine>
          {t_i18n(
            "{count, plural, one {{modules} not connected for this user: partner tasks get nothing from it.} other {{modules} not connected for this user: partner tasks get nothing from them.}}",
            { count: notConnected.length, modules: formatList(notConnected, locale) },
          )}
        </A2AWarningLine>
      )}
    </div>
  );
}
