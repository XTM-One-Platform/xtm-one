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
 * that was deleted, or is no longer shared with them, is said here too, and a
 * templates list that cannot be read stays this card's own error.
 */
import { useId } from "react";
import { Icon } from "@filigran/design-system";

import { useSchemeLabel } from "@/components/presentation/scheme-label";
import { templateOwnTheme } from "@/components/presentation/template-deck-defaults";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SettingsField, SettingsFieldGrid, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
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
  const templates = useTemplateContainers({ kind: "presentation" }, { throwOnError: false });
  const save = useUpdateProfile();
  const templateFieldId = useId();
  const themeFieldId = useId();
  const noteId = useId();

  const savedId = user?.preferred_presentation_template_id ?? null;
  const savedTheme = user?.preferred_presentation_theme ?? null;
  const rows = templates.data ?? [];
  const picked = rows.find((row) => row.id === savedId);
  const gone = savedId !== null && !!templates.data && !picked;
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

  const problem = gone
    ? t_i18n("Your saved template no longer exists, or is no longer shared with you. Choose another one: until then, you are asked in the chat.")
    : unsupported
      ? t_i18n("Your saved template does not support your saved theme. Choose another theme: until then, you are asked in the chat.")
      : null;
  const disabled = save.isPending || !user || !templates.data;
  const describedBy = (fieldId: string) => (problem ? `${settingsFieldHintId(fieldId)} ${noteId}` : settingsFieldHintId(fieldId));

  return (
    <Card data-testid="profile.usual-presentation">
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 content-base">
          <Icon name="presentation" size={16} className="text-default-secondary" />
          {t_i18n("Usual presentation template")}
        </CardTitle>
        <CardDescription className="content-compact">
          {t_i18n("The design of the new presentations you ask for in a chat. Once a template is saved, it is used without asking you. Name another one in your message to use it once.")}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 pt-0">
        {templates.isError && !templates.data ? (
          <div role="alert" className="flex flex-wrap items-center gap-3 content-compact text-feedback-error-primary">
            {t_i18n("The templates could not be loaded. Your saved choice has not changed.")}
            <Button type="button" variant="outline" size="sm" onClick={() => void templates.refetch()}>
              {t_i18n("Try again")}
            </Button>
          </div>
        ) : (
          <SettingsFieldGrid>
            <SettingsField
              id={templateFieldId}
              label={t_i18n("Template")}
              helper={t_i18n("Choose \"Ask me each time\" to decide in each chat.")}
              info={t_i18n("Read by the assistants you ask for a presentation in a chat, and by the \"New presentation\" window, which starts on it. With \"Ask me each time\", the assistant asks you when you can see several templates. Automations use the platform's default template instead.")}
            >
              <SearchableSelect
                id={templateFieldId}
                aria-labelledby={settingsFieldLabelId(templateFieldId)}
                aria-describedby={describedBy(templateFieldId)}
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
            </SettingsField>
            <SettingsField
              id={themeFieldId}
              label={t_i18n("Theme")}
              helper={
                picked && savedTheme === null
                  ? t_i18n("This template's own theme is {theme}.", { theme: schemeLabel(templateOwnTheme(picked)) })
                  : t_i18n("Only a theme the template supports can be used.")
              }
              info={t_i18n("Dark or light slides, read together with the template. \"The template's own theme\" uses the default theme set in the template, or dark when it sets none and supports it. A theme saved without a template applies to the template you choose in the chat, when that template supports it.")}
            >
              <Select value={savedTheme ?? TEMPLATE_THEME} onValueChange={onTheme} disabled={disabled}>
                <SelectTrigger
                  id={themeFieldId}
                  className="w-full min-w-0"
                  aria-labelledby={settingsFieldLabelId(themeFieldId)}
                  aria-describedby={describedBy(themeFieldId)}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent aria-labelledby={settingsFieldLabelId(themeFieldId)}>
                  <SelectItem value={TEMPLATE_THEME}>{t_i18n("The template's own theme")}</SelectItem>
                  {BOTH_SCHEMES.map((scheme) => (
                    <SelectItem key={scheme} value={scheme} disabled={!schemes.includes(scheme)}>
                      {schemeLabel(scheme)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </SettingsField>
          </SettingsFieldGrid>
        )}
        {problem && (
          <p id={noteId} role="status" className="content-compact text-feedback-warning-tertiary">
            {problem}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
