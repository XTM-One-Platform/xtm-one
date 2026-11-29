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
 * Settings > Agents and automations > Platform Health > Status (#2961): every switch that decides
 * whether something runs, one line each, with why it cannot run when a prerequisite is missing. The
 * detail of each one (scope, ceilings, crons, recipients) stays in the groups below; only the switch
 * lives here. Same draft and Save as the section's other blocks; no setting renamed, no API change.
 */
import { useId } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";

import { SettingsSwitchField } from "@/components/ui/settings-form";
import { SECTION_BAR_ANCHOR_CLASS } from "@/components/ui/section-index";
import { SettingsReadField } from "@/components/ui/settings-read-view";
import { useHealthAnalysis } from "@/hooks/api/useHealthApi";
import { useGeneralAssistantConfig, useModelAnnouncementStatus } from "@/hooks/api/useSettingsApi";
import { useAiEnabled, useIsXtmOne } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { HealthModuleAnalystSettings, HealthSettings } from "@/types";

import { BlockTitle, type BlockProps } from "./health-block";

/** The design-system glyph of the Status block. */
const PowerGlyph = ({ className }: { className?: string }) => <Icon name="sliders-horizontal" size={16} className={className} aria-hidden />;

/** The anchor of each switch of the Status group: a link lands on its line (the module cards' Analyse now). */
const HEALTH_SWITCH_ANCHORS = {
  xtmOne: "health-settings-xtm-one",
  modules: "health-settings-modules",
  analysis: "health-settings-analysis",
  alerts: "health-settings-alert-emails",
  dryRun: "health-settings-dry-run",
} as const;

/** The schedule's four cycles, as `HealthSchedules` names their switches. */
const CYCLE_SWITCHES = ["memory_enabled", "quality_enabled", "flows_enabled", "digest_enabled"] as const;

/** How many of the schedule's cycles are on. */
function cyclesOn(draft: HealthSettings): number {
  return CYCLE_SWITCHES.filter((key) => draft.schedules?.[key]).length;
}

/**
 * Why the analysis cannot run although it is on, or `null`: AI off, no routing model, ceilings
 * not set. The same prerequisites the server reads (`analysis.py`), worded once.
 */
function analysisBlocker(
  { aiEnabled, routingModel, ceilingsSet }: { aiEnabled: boolean; routingModel: string | null | undefined; ceilingsSet: boolean | undefined },
): "ai_off" | "no_routing_model" | "ceilings_not_set" | null {
  if (!aiEnabled) return "ai_off";
  if (!routingModel) return "no_routing_model";
  if (ceilingsSet === false) return "ceilings_not_set";
  return null;
}

/** The plain words of each analysis blocker. @i18n-keys */
const ANALYSIS_BLOCKER_LABELS = {
  ai_off: "Cannot run: AI is off on this platform.",
  no_routing_model: "Cannot run: no routing model is set in AI models.",
  ceilings_not_set: "Cannot run: a spend ceiling of the analysis is empty.",
} as const;

/** The link that removes each blocker. */
const ANALYSIS_BLOCKER_LINKS = {
  ai_off: "/settings/platform",
  no_routing_model: "/settings/ai",
  ceilings_not_set: "#health-settings-spend",
} as const;

/** One switch of the Status group: the switch in edit mode, On or Off at rest, its status line under it. */
function SwitchLine({
  anchor,
  label,
  helper,
  info,
  checked,
  editing,
  onToggle,
  status,
  testId,
}: {
  anchor: string;
  label: string;
  helper: string;
  info: string;
  checked: boolean;
  editing: boolean;
  onToggle: (value: boolean) => void;
  status?: React.ReactNode;
  testId: string;
}) {
  const { t_i18n } = useFormatter();
  const id = useId();
  return (
    <div id={anchor} className={cn("min-w-0 space-y-1", SECTION_BAR_ANCHOR_CLASS)} data-testid={testId}>
      {editing ? (
        <SettingsSwitchField id={id} label={label} helper={helper} info={info} checked={checked} onCheckedChange={onToggle} />
      ) : (
        <SettingsReadField label={label} info={info} value={checked ? t_i18n("On") : t_i18n("Off")} />
      )}
      {status ? (
        <p className={cn("content-compact text-default-secondary", !editing && "px-3")} data-testid={`${testId}.status`}>
          {status}
        </p>
      ) : null}
    </div>
  );
}

export function HealthStatusBlock({ draft, editing, onChange }: BlockProps) {
  const { t_i18n } = useFormatter();
  const isXtmOne = useIsXtmOne();
  const aiEnabled = useAiEnabled();
  const { data: ga } = useGeneralAssistantConfig();
  const { data: analysisOverview } = useHealthAnalysis();
  const { data: mail } = useModelAnnouncementStatus();
  const analyst = draft.module_analyst as HealthModuleAnalystSettings | undefined;
  const blocker = draft.analysis.enabled
    ? analysisBlocker({ aiEnabled, routingModel: ga?.routing_model, ceilingsSet: analysisOverview?.ceilings_set })
    : null;
  const needsXtmOne = !draft.enabled ? t_i18n("Cannot run while Platform Health for XTM One is off.") : null;
  const on = cyclesOn(draft);
  return (
    <div data-testid="health.status">
      <BlockTitle
        icon={PowerGlyph}
        title={t_i18n("Status")}
        hint={t_i18n("Every switch of Platform Health, and why it cannot run when something is missing. Their settings are in the groups below.")}
      />
      <div className="grid grid-cols-1 gap-3 rounded-sm bg-elevation-default p-3.5 md:grid-cols-2 md:gap-x-10">
        <SwitchLine
          anchor={HEALTH_SWITCH_ANCHORS.xtmOne}
          testId="health.status.xtm-one"
          label={t_i18n("Platform Health for XTM One")}
          helper={t_i18n("Supervises agents, fleets and flows: schedules, signals and proposals.")}
          info={t_i18n("On: Platform Health watches its scope, runs its schedules and proposes improvements within its budget. Off: it reads nothing and starts no work; its settings are kept.")}
          checked={draft.enabled}
          editing={editing}
          onToggle={(enabled) => onChange({ ...draft, enabled })}
          status={draft.enabled ? t_i18n("{on} of {total, plural, one {# schedule cycle} other {# schedule cycles}} on.", { on, total: CYCLE_SWITCHES.length }) : null}
        />
        {isXtmOne && analyst ? (
          <SwitchLine
            anchor={HEALTH_SWITCH_ANCHORS.modules}
            testId="health.status.modules"
            label={t_i18n("Platform Health for the modules")}
            helper={t_i18n("Investigates OpenCTI, OpenAEV and OpenCRQ read-only (Module Analyst).")}
            info={t_i18n("On: the Module Analyst investigates each registered module read-only when its findings change and once a day, within its ceilings. Off: no module is investigated. The modules' own checks come from their push and are shown whatever this says.")}
            checked={analyst.enabled}
            editing={editing}
            onToggle={(enabled) => onChange({ ...draft, module_analyst: { ...analyst, enabled } })}
            status={
              analyst.enabled
                ? needsXtmOne ?? (!draft.module_run_as_user_id ? t_i18n("Cannot run: no run-as user is set below.") : null)
                : null
            }
          />
        ) : null}
        <SwitchLine
          anchor={HEALTH_SWITCH_ANCHORS.analysis}
          testId="health.status.analysis"
          label={t_i18n("Analyse the findings")}
          helper={t_i18n("Runs once a day at most, only for modules whose findings changed.")}
          info={t_i18n("On: once a day, the routing model explains each module's open findings when they changed, within the ceilings below. Off: no model is called. Needs AI to be on.")}
          checked={draft.analysis.enabled}
          editing={editing}
          onToggle={(enabled) => onChange({ ...draft, analysis: { ...draft.analysis, enabled } })}
          status={
            blocker ? (
              <Link className="underline underline-offset-2" to={ANALYSIS_BLOCKER_LINKS[blocker]}>
                {t_i18n(ANALYSIS_BLOCKER_LABELS[blocker])}
              </Link>
            ) : null
          }
        />
        <SwitchLine
          anchor={HEALTH_SWITCH_ANCHORS.alerts}
          testId="health.status.alert-emails"
          label={t_i18n("Send alert emails")}
          helper={t_i18n("Emails the recipients set in Alerts about health findings.")}
          info={t_i18n("On: Platform Health emails the recipients below about its findings, from the platform sender. Off: nothing is sent. Nothing is sent either while the platform email (SMTP) is not configured.")}
          checked={draft.alert_emails.enabled}
          editing={editing}
          onToggle={(enabled) => onChange({ ...draft, alert_emails: { ...draft.alert_emails, enabled } })}
          status={
            draft.alert_emails.enabled && mail && !mail.email_configured
              ? t_i18n("Cannot send: the platform email (SMTP) is not configured.")
              : null
          }
        />
        <SwitchLine
          anchor={HEALTH_SWITCH_ANCHORS.dryRun}
          testId="health.status.dry-run"
          label={t_i18n("Log every write instead of executing it")}
          helper={t_i18n("Use it to see what Platform Health would do before letting it act.")}
          info={t_i18n("On: every write of every Platform Health agent is logged and not executed; digests count them. Off: Platform Health acts within its scope and budget.")}
          checked={draft.dry_run}
          editing={editing}
          onToggle={(dry_run) => onChange({ ...draft, dry_run })}
        />
      </div>
    </div>
  );
}
