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

/**
 * The person's usual presentation template and theme, on Profile > Profile: a
 * new deck they ask for in a chat takes them instead of asking. An agent they
 * tell ("always use X, light") saves the same two fields. A saved template
 * that was deleted, or is no longer shared with them, is said here too.
 */
import { useId } from "react";
import { Icon } from "@filigran/design-system";

import { useSchemeLabel } from "@/components/presentation/scheme-label";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useToast } from "@/components/ui/toast";
import { useMe, useUpdateProfile } from "@/hooks/api/useAuthApi";
import { useTemplateContainers } from "@/hooks/api/useTemplateContainerApi";
import { useFormatter } from "@/i18n";
import type { PresentationTheme } from "@/types";

/** Picker values for "nothing saved": neither control takes an empty value. */
const ASK = "__ask__";
const TEMPLATE_THEME = "__template__";

const BOTH_SCHEMES: readonly PresentationTheme[] = ["dark", "light"];

export function UsualPresentationCard() {
  const { t_i18n } = useFormatter();
  const schemeLabel = useSchemeLabel();
  const { toast } = useToast();
  const { data: user } = useMe();
  const templates = useTemplateContainers({ kind: "presentation" });
  const save = useUpdateProfile();
  const templateFieldId = useId();
  const themeFieldId = useId();
  const noteId = useId();

  const savedId = user?.preferred_presentation_template_id ?? null;
  const savedTheme = user?.preferred_presentation_theme ?? null;
  const rows = templates.data ?? [];
  const picked = rows.find((row) => row.id === savedId);
  const gone = savedId !== null && templates.isSuccess && !picked;
  const schemes = picked?.supported_schemes ?? BOTH_SCHEMES;
  const unsupported = !!picked && savedTheme !== null && !schemes.includes(savedTheme);

  const write = (templateId: string | null, theme: PresentationTheme | null) =>
    save.mutate(
      { preferred_presentation_template_id: templateId, preferred_presentation_theme: theme },
      { onError: () => toast({ title: t_i18n("Your usual presentation template was not changed"), variant: "error" }) },
    );
  const onTemplate = (next: string) => {
    const row = rows.find((candidate) => candidate.id === next);
    // A theme the new template cannot wear is dropped rather than refused.
    const theme = row && savedTheme && !row.supported_schemes.includes(savedTheme) ? null : savedTheme;
    write(row?.id ?? null, theme);
  };
  const onTheme = (next: string) => write(picked?.id ?? null, BOTH_SCHEMES.find((scheme) => scheme === next) ?? null);

  const problem = templates.isError
    ? t_i18n("The templates could not be loaded. Reload the page to change your choice.")
    : gone
      ? t_i18n("Your saved template no longer exists, or is no longer shared with you. Choose another one: until then, you are asked in the chat.")
      : unsupported
        ? t_i18n("Your saved template does not support your saved theme. Choose another theme: until then, you are asked in the chat.")
        : null;
  const disabled = save.isPending || !user || !templates.isSuccess;

  return (
    <Card data-testid="profile.usual-presentation">
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 content-base">
          <Icon name="presentation" size={16} className="text-default-secondary" />
          {t_i18n("Usual presentation template")}
        </CardTitle>
        <CardDescription className="content-compact">
          {t_i18n("New presentations you ask for in a chat use this template and theme without asking you. Name another one in your message to use it once.")}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 pt-0">
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <Label id={`${templateFieldId}-label`} htmlFor={templateFieldId}>{t_i18n("Template")}</Label>
            <SearchableSelect
              id={templateFieldId}
              aria-labelledby={`${templateFieldId}-label`}
              aria-describedby={problem ? noteId : undefined}
              options={rows.map((row) => ({
                value: row.id,
                label: row.name,
                description: row.supported_schemes.map(schemeLabel).join(" / "),
              }))}
              pinned={[{ value: ASK, label: t_i18n("Ask me each time") }]}
              value={gone ? "" : (savedId ?? ASK)}
              onValueChange={onTemplate}
              placeholder={gone ? t_i18n("Choose a template") : t_i18n("Loading templates...")}
              disabled={disabled}
            />
          </div>
          <div className="space-y-1">
            <Label id={`${themeFieldId}-label`} htmlFor={themeFieldId}>{t_i18n("Theme")}</Label>
            <Select value={savedTheme ?? TEMPLATE_THEME} onValueChange={onTheme} disabled={disabled}>
              <SelectTrigger
                id={themeFieldId}
                className="w-full min-w-0"
                aria-labelledby={`${themeFieldId}-label`}
                aria-describedby={problem ? noteId : undefined}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={TEMPLATE_THEME}>{t_i18n("The template's own theme")}</SelectItem>
                {BOTH_SCHEMES.map((scheme) => (
                  <SelectItem key={scheme} value={scheme} disabled={!schemes.includes(scheme)}>
                    {schemeLabel(scheme)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>
        {problem && (
          <p id={noteId} role="status" className="content-compact text-feedback-warning-tertiary">
            {problem}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
