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

import type { A2ARunAsModules } from "@/hooks/api/useA2AApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";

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
    <div className="space-y-1 rounded-sm bg-feedback-alert-primary/10 px-2 py-1 text-feedback-warning-tertiary" data-testid="a2a-run-as-modules">
      {refused.length > 0 && (
        <p>{t_i18n("No account in {modules} for this user: partner tasks get nothing from there.", { modules: formatList(refused, locale) })}</p>
      )}
      {notConnected.length > 0 && (
        <p>{t_i18n("{modules} not connected for this user: partner tasks get nothing from there.", { modules: formatList(notConnected, locale) })}</p>
      )}
    </div>
  );
}
