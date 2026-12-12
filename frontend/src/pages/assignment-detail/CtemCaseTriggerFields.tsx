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
 * The fields of the "CTEM case" trigger tile (#5222): which case events start a
 * run, picked among the `ctem_case.*` events only. Saved as a `platform_event`
 * trigger (`lib/ctem-case-trigger.ts`); none picked takes every case event.
 */
import { Chip } from "@filigran/design-system";
import { useId, useMemo } from "react";
import { Label } from "@/components/ui/label";
import { MultiSelect } from "@/components/ui/multi-select";
import { useFormatter } from "@/i18n";
import { CTEM_CASE_EVENTS, CTEM_CASE_TILE, ctemCaseDraft } from "@/lib/ctem-case-trigger";
import { TRIGGER_ICONS } from "@/lib/constants";
import { platformEventLabel } from "@/lib/platform-events";
import type { TriggerConfig } from "@/types";

function useEventOptions() {
  const { t_i18n } = useFormatter();
  return useMemo(
    () => CTEM_CASE_EVENTS.map((e) => ({ value: e, label: t_i18n(platformEventLabel(e) ?? e) })),
    [t_i18n],
  );
}

export function CtemCaseTriggerFields({ events, onChange }: { events: string[]; onChange: (next: string[]) => void }) {
  const { t_i18n } = useFormatter();
  const options = useEventOptions();
  const fieldId = `${useId()}-events`;
  const toggle = (value: string) =>
    onChange(events.includes(value) ? events.filter((e) => e !== value) : [...events, value]);

  return (
    <div className="space-y-4 rounded-sm bg-elevation-hover p-3">
      <div className="space-y-1.5">
        <Label htmlFor={fieldId} className="block text-default-secondary">
          {t_i18n("Starts a run on")} <span className="text-default-secondary">{t_i18n("(optional)")}</span>
        </Label>
        <MultiSelect
          id={fieldId}
          options={options}
          selected={events}
          onToggle={toggle}
          placeholder={t_i18n("Every case event")}
          aria-label={t_i18n("Starts a run on")}
          searchPlaceholder={t_i18n("Search...")}
          emptyOptionsLabel={t_i18n("No value found")}
          noMatchLabel={t_i18n("No match")}
          sort={false}
        />
      </div>
      <p className="content-caption text-default-secondary">
        {t_i18n("A run starts for each matching case event, within the assignment's runs in parallel. The agent reads the case with get_ctem_case and its own permissions.")}
      </p>
    </div>
  );
}

/** The read-only summary of a CTEM case trigger: its events as chips, "Every case event" when it holds all of them. */
export function CtemCaseSummary({ config }: { config: TriggerConfig }) {
  const { t_i18n } = useFormatter();
  const options = useEventOptions();
  const events = ctemCaseDraft("platform_event", config);
  const every = CTEM_CASE_EVENTS.every((e) => events.includes(e));
  const labels = new Map<string, string>(options.map((o) => [o.value, o.label]));
  const Icon = TRIGGER_ICONS[CTEM_CASE_TILE];
  return (
    <div className="space-y-3 rounded-sm bg-elevation-hover border border-elevation-subtle-soft p-4">
      <div className="flex items-center gap-2">
        <Icon className="h-4 w-4 text-accent" aria-hidden />
        <p className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("CTEM case")}</p>
      </div>
      <div className="space-y-1">
        <p className="content-caption text-default-secondary">{t_i18n("Starts a run on")}</p>
        {every ? (
          <p className="content-base">{t_i18n("Every case event")}</p>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {events.map((e) => (
              <Chip key={e} label={labels.get(e) ?? e} className="shrink-0" data-testid="ctem-case-summary-value" />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
