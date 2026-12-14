// SPDX-License-Identifier: Apache-2.0

/**
 * Settings > Organization > CTEM case sync (#1889): how CTEM cases sync
 * with the ticketing target (#917, dev-docs/ctem-ticketing.md).
 *
 * Read view: one tile per setting, the program default named when a value is
 * not set. Edit view: the record type, the labels,
 * the priority per severity, the status mapping (the system's status name to a
 * case ticket status, read before the system's own categories), the Jira
 * resolution mapping (#4935: a ticket closed Won't Do is cancelled, detached and
 * never reopened), and the three loop switches (done asks the re-test, a
 * reopened case reopens or links its ticket or reopens nothing, the due date
 * from the SLA, with the lead of a ticket opened after a breached SLA, #5410). Part of the whole-profile form: nothing
 * is written until the profile is saved, and the next sync reads it with no
 * restart. On a Jira target, the project fields by severity and the default
 * assignee (#4899) come from CasesTicketingJiraFields; the ticket eligibility
 * policy (#4904) from CasesTicketingPolicy.
 */
import { Icon } from "@filigran/design-system";
import type * as React from "react";
import { useEffect, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { InfoTip } from "@/components/ui/info-tip";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, SettingsFieldGrid, SettingsSwitchField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { SettingsReadField, SettingsReadGrid } from "@/components/ui/settings-read-view";
import { TagInput } from "@/components/ui/tag-input";
import { useFormatter } from "@/i18n";
import {
  BREACHED_LEAD_DAYS_MAX,
  BREACHED_LEAD_DAYS_MIN,
  breachedLeadDaysOf,
  CASE_SEVERITIES,
  CASE_TICKET_STATUSES,
  type CaseTicketStatus,
  isSupportedRecordType,
  mapsTicketResolutions,
  SERVICENOW_RECORD_TYPES,
  type ServiceNowRecordType,
  type TicketingSync,
  ticketingDefaults,
  ticketingSyncOf,
} from "@/lib/organization-profile";

import { CasesTicketingJiraFields } from "./CasesTicketingJiraFields";
import { CasesTicketingPolicy } from "./CasesTicketingPolicy";
import type { TicketingSyncRefusal } from "./organization-ticketing-refusal";

/** @i18n-keys */
const ON_REOPEN_LABELS = {
  reopen: "Reopen the same ticket",
  linked: "Open a linked ticket",
  off: "Reopen nothing, note it on the case",
} as const satisfies Record<TicketingSync["on_reopen"], string>;

/** @i18n-keys */
const TICKET_STATUS_LABELS = {
  open: "Open (ticket)",
  in_progress: "In progress (ticket)",
  done: "Done (ticket)",
  cancelled: "Cancelled (ticket)",
} as const satisfies Record<CaseTicketStatus, string>;

/**
 * The one-line meaning of each ServiceNow table the CTEM case sync writes to:
 * the Record type of a ServiceNow target is a pick among these, never free
 * text, since the backend refuses any other table (#923 UX round 3 B1). @i18n-keys
 */
const SERVICENOW_RECORD_TYPE_MEANINGS = {
  incident: "Break-fix: restore something that is broken.",
  change_request: "Planned change: a fix rolled out under change control.",
  problem: "Root cause: the cause behind repeated incidents.",
} as const satisfies Record<ServiceNowRecordType, string>;

/**
 * The info bubble of each field, the same text in read and edit mode: what it
 * is, a real example, what uses it (the CTEM case sync of ctem.mobilize) and
 * what happens when it is empty. @i18n-keys
 */
const FIELD_INFO = {
  record_type:
    "The kind of record each ticket is. Example: Task or Bug in Jira, incident or change_request in ServiceNow. Used by the CTEM case sync when it opens a ticket. Empty: the default named under the field.",
  labels:
    "Labels put on every ticket the CTEM case sync opens, to find them in the ticketing system. Example: ctem, security. Empty: tickets carry no label.",
  priority:
    "The ticket priority for a case of this severity, as the ticketing system names it. Example: Highest in Jira, 1 in ServiceNow. Used by the CTEM case sync on create and update. Empty: the default named under the field.",
  status_map:
    "Your own ticket status names mapped to the case ticket status. Example: Jira Ready for QA to Done. Read by the CTEM case sync before the system's own status categories. Empty: the system's categories alone decide (To Do, In Progress, Done; New, In Progress, Resolved).",
  done_retest:
    "Whether a ticket moved to done asks for the case's re-test. Example: the owner closes the ticket, the re-test runs, the case resolves only if it passes. Used by the CTEM case sync. Off: a done ticket changes nothing on the case.",
  on_reopen:
    "What the CTEM case sync does with the ticket when a failed re-test reopens its case. Example: reopen the same ticket with a comment naming the case and the reason, open a new one linked to it, or reopen nothing and note it on the case. A ticket its owner closed as Won't Do is never reopened. Default: reopen the same ticket.",
  resolution_map:
    "Jira only: the resolution of a closed ticket mapped to the case ticket status. Example: Out of scope to Cancelled. Read after the status mapping. A ticket read Cancelled is detached from its case: no re-test, never reopened. Empty: Won't Do, Cancelled, Declined and Duplicate are Cancelled, any other resolution follows the status.",
  due_sla:
    "Whether the ticket's due date is the case's SLA due date. Example: a P1 case due in 24 hours gives a ticket due the same day. Used by the CTEM case sync on create and update. Off: tickets carry no due date.",
  breached_lead:
    "The due date of a ticket opened once its case's SLA is already past, in business days after the ticket is opened. Example: 2 gives a ticket opened on a Thursday a due date on the next Monday, and its description keeps the original SLA date marked breached. Used by the CTEM case sync on create; an update never moves the due date. 0: due the day it is opened.",
} as const;

interface Props {
  /** The stored sync; absent on an older profile (the defaults apply). */
  sync: TicketingSync | undefined;
  /** The provider of the ticketing integration (jira, servicenow...), "" when none is set. */
  provider: string;
  editing: boolean;
  onChange: (sync: TicketingSync) => void;
  idPrefix: string;
  /** The ticketing target being edited (#4899): the Jira fields and users are read from it. */
  target?: { integration: string; project: string };
  /** A save refusal naming a field map entry or the assignee (#4899), drawn on that control. */
  syncRefusal?: TicketingSyncRefusal | null;
  onSyncRefusalClear?: () => void;
  /** Draw every field error now (the dialog's Save was pressed), not only after a field is left. */
  showErrors?: boolean;
  /** Told whether a typed value the save would refuse is in the form (#5410 UX r1 B2): the dialog holds Save. */
  onInvalidChange?: (invalid: boolean) => void;
  /** The saved Jira assignee with the name the behaviours list resolved (#5394), the same name as the table. */
  savedAssignee?: { id: string; name: string | null } | null;
}

export function CasesTicketingSync({
  sync: stored,
  provider,
  editing,
  onChange,
  idPrefix,
  target,
  syncRefusal = null,
  onSyncRefusalClear,
  showErrors = false,
  onInvalidChange,
  savedAssignee = null,
}: Props) {
  const { t_i18n } = useFormatter();
  const info = (key: keyof typeof FIELD_INFO) => t_i18n(FIELD_INFO[key]);
  const sync = ticketingSyncOf(stored);
  // #5410 UX r1 B2: the lead keeps the typed text (an emptied field stays empty); only a whole number
  // within the bounds reaches the sync, anything else is shown invalid on blur or Save and holds Save.
  const [leadText, setLeadText] = useState(String(sync.breached_lead_days));
  const [leadLeft, setLeadLeft] = useState(false);
  const leadInvalid = editing && sync.due_date_from_sla && breachedLeadDaysOf(leadText) === null;
  useEffect(() => {
    onInvalidChange?.(leadInvalid);
    return () => onInvalidChange?.(false);
  }, [leadInvalid, onInvalidChange]);
  const defaults = ticketingDefaults(provider);
  const set = (patch: Partial<TicketingSync>) => onChange({ ...sync, ...patch });
  const statusRows = Object.entries(sync.status_map);
  const priorityLine = CASE_SEVERITIES.map((severity) => `${severity}: ${sync.priority_map[severity] || defaults.priority[severity]}`).join(" · ");
  // The project fields and the default assignee are Jira's alone (#4483): never shown for ServiceNow.
  const jiraTarget = provider === "jira" && Boolean(target?.integration && target.project);
  const jiraFields = (mode: boolean, wideTiles?: React.ReactNode) =>
    jiraTarget && target ? (
      <CasesTicketingJiraFields
        sync={sync}
        target={target}
        editing={mode}
        set={set}
        idPrefix={idPrefix}
        refusal={syncRefusal}
        onRefusalClear={onSyncRefusalClear}
        wideTiles={wideTiles}
        savedAssignee={savedAssignee}
      />
    ) : null;
  const statusLine = statusRows.length
    ? statusRows.map(([name, status]) => `${name} → ${t_i18n(TICKET_STATUS_LABELS[status as CaseTicketStatus] ?? status)}`).join(" · ")
    : t_i18n("The system's own status categories");
  // #4935: the resolution of a closed Jira ticket; no other provider has a resolution the sync reads.
  const jira = mapsTicketResolutions(provider);
  const resolutionRows = Object.entries(sync.resolution_map);
  const resolutionLine = resolutionRows.length
    ? resolutionRows.map(([name, status]) => `${name} → ${t_i18n(TICKET_STATUS_LABELS[status as CaseTicketStatus] ?? status)}`).join(" · ")
    : t_i18n("Won't Do, Cancelled, Declined and Duplicate are Cancelled");

  if (!editing) {
    // A balanced read grid (#5036): the half-width tiles first, in pairs, then the full-width ones, so no
    // tile sits beside an empty cell. Six half tiles without the Jira default assignee (ServiceNow, or Jira
    // with no target, #5149 removed "Ticket for a case"); with it, Due date from the SLA comes after the
    // assignee and spans the row.
    const dueTile = (
      <SettingsReadField
        label={t_i18n("Due date from the SLA")}
        info={info("due_sla")}
        value={
          sync.due_date_from_sla
            ? t_i18n("On, {count, plural, one {# business day} other {# business days}} after a breached SLA", { count: sync.breached_lead_days })
            : t_i18n("Off")
        }
        wide={jiraTarget}
      />
    );
    const wideTiles = (
      <>
        {jiraTarget && dueTile}
        <SettingsReadField label={t_i18n("Status mapping")} info={info("status_map")} value={statusLine} wide />
        {jira && <SettingsReadField label={t_i18n("Resolution mapping")} info={info("resolution_map")} value={resolutionLine} wide />}
      </>
    );
    return (
      <SettingsReadGrid data-testid="settings.organization.ticketing-sync">
        <SettingsReadField
          label={t_i18n("Record type")}
          info={info("record_type")}
          value={sync.record_type || t_i18n("Default: {value}", { value: defaults.record_type })}
        />
        <SettingsReadField
          label={t_i18n("Labels")}
          info={info("labels")}
          value={
            sync.labels.length > 0 && (
              <span className="flex flex-wrap gap-1.5">
                {sync.labels.map((label) => (
                  <Badge key={label} variant="secondary" className="font-normal content-base">
                    {label}
                  </Badge>
                ))}
              </span>
            )
          }
        />
        <SettingsReadField label={t_i18n("Priority by severity")} info={info("priority")} value={priorityLine} />
        <SettingsReadField label={t_i18n("Done asks for the re-test")} info={info("done_retest")} value={t_i18n(sync.done_starts_retest ? "On" : "Off")} />
        <SettingsReadField label={t_i18n("Case reopened")} info={info("on_reopen")} value={t_i18n(ON_REOPEN_LABELS[sync.on_reopen])} />
        {!jiraTarget && dueTile}
        {jiraTarget ? jiraFields(false, wideTiles) : wideTiles}
        <CasesTicketingPolicy sync={sync} editing={false} set={set} idPrefix={idPrefix} />
      </SettingsReadGrid>
    );
  }

  const setStatusRow = (index: number, name: string, status: string) => {
    const rows = statusRows.map((row, i) => (i === index ? [name, status] : row));
    set({ status_map: Object.fromEntries(rows) });
  };
  const removeStatusRow = (index: number) => set({ status_map: Object.fromEntries(statusRows.filter((_, i) => i !== index)) });
  // A new row starts with an empty name; the save drops a row whose name stays empty.
  const addStatusRow = () => set({ status_map: { ...sync.status_map, "": "done" } });
  const setResolutionRow = (index: number, name: string, status: string) => {
    const rows = resolutionRows.map((row, i) => (i === index ? [name, status] : row));
    set({ resolution_map: Object.fromEntries(rows) });
  };
  const removeResolutionRow = (index: number) => set({ resolution_map: Object.fromEntries(resolutionRows.filter((_, i) => i !== index)) });
  const addResolutionRow = () => set({ resolution_map: { ...sync.resolution_map, "": "cancelled" } });
  // ServiceNow: the record type is one of the three tables the sync writes to; a
  // table stored before that rule (or through the API) is shown invalid inline,
  // named in the trigger and in the error (#923 UX round 4 B1). No Clear control:
  // an empty value is the default, and the trigger keeps the column width (B2).
  const serviceNow = provider === "servicenow";
  const recordTypeRefused = !isSupportedRecordType(provider, sync.record_type);

  return (
    <div className="space-y-4" data-testid="settings.organization.ticketing-sync-form">
      <SettingsFieldGrid>
        <SettingsField
          id={`${idPrefix}-on-reopen`}
          label={t_i18n("Case reopened")}
          helper={t_i18n("When a failed re-test reopens the case.")}
          info={info("on_reopen")}
        >
          <SearchableSelect
            id={`${idPrefix}-on-reopen`}
            aria-labelledby={settingsFieldLabelId(`${idPrefix}-on-reopen`)}
            aria-describedby={settingsFieldHintId(`${idPrefix}-on-reopen`)}
            searchable="auto"
            sort={false}
            options={(Object.keys(ON_REOPEN_LABELS) as TicketingSync["on_reopen"][]).map((value) => ({ value, label: t_i18n(ON_REOPEN_LABELS[value]) }))}
            value={sync.on_reopen}
            onValueChange={(value) => set({ on_reopen: value as TicketingSync["on_reopen"] })}
          />
        </SettingsField>
        <SettingsField
          id={`${idPrefix}-record-type`}
          label={t_i18n("Record type")}
          helper={
            serviceNow
              ? t_i18n("The ServiceNow table each ticket is created in. Empty: {value}.", { value: defaults.record_type })
              : t_i18n("The Jira issue type or the ServiceNow table. Empty: {value}.", { value: defaults.record_type })
          }
          error={
            recordTypeRefused
              ? t_i18n("The table {value} has no ticketing sync. Pick incident, change_request or problem.", { value: sync.record_type.trim() })
              : undefined
          }
          info={info("record_type")}
        >
          {serviceNow ? (
            <SearchableSelect
              id={`${idPrefix}-record-type`}
              aria-labelledby={settingsFieldLabelId(`${idPrefix}-record-type`)}
              aria-describedby={settingsFieldHintId(`${idPrefix}-record-type`)}
              aria-invalid={recordTypeRefused || undefined}
              searchable="auto"
              sort={false}
              placeholder={t_i18n("Default: {value}", { value: defaults.record_type })}
              options={[
                ...SERVICENOW_RECORD_TYPES.map((value) => ({ value, label: value, description: t_i18n(SERVICENOW_RECORD_TYPE_MEANINGS[value]) })),
                // The stored refused table stays visible in the trigger, never pickable again.
                ...(recordTypeRefused ? [{ value: sync.record_type, label: sync.record_type, disabled: true }] : []),
              ]}
              value={sync.record_type}
              onValueChange={(value) => set({ record_type: value })}
            />
          ) : (
            <Input
              id={`${idPrefix}-record-type`}
              aria-labelledby={settingsFieldLabelId(`${idPrefix}-record-type`)}
              aria-describedby={settingsFieldHintId(`${idPrefix}-record-type`)}
              placeholder={defaults.record_type}
              value={sync.record_type}
              onChange={(e) => set({ record_type: e.target.value })}
            />
          )}
        </SettingsField>
        {CASE_SEVERITIES.map((severity) => (
          <SettingsField
            key={severity}
            id={`${idPrefix}-priority-${severity}`}
            label={t_i18n("Priority for {severity} cases", { severity })}
            helper={t_i18n("Empty: {value}.", { value: defaults.priority[severity] })}
            info={info("priority")}
          >
            <Input
              id={`${idPrefix}-priority-${severity}`}
              aria-labelledby={settingsFieldLabelId(`${idPrefix}-priority-${severity}`)}
              aria-describedby={settingsFieldHintId(`${idPrefix}-priority-${severity}`)}
              placeholder={defaults.priority[severity]}
              value={sync.priority_map[severity] ?? ""}
              onChange={(e) => set({ priority_map: { ...sync.priority_map, [severity]: e.target.value } })}
            />
          </SettingsField>
        ))}
        <SettingsField id={`${idPrefix}-labels`} label={t_i18n("Labels")} helper={t_i18n("Every ticket carries them.")} info={info("labels")} wide>
          {/* Ticketing labels are case-sensitive and owned by the ticketing system: kept as typed, no platform tag suggestions. */}
          <TagInput
            id={`${idPrefix}-labels`}
            aria-labelledby={settingsFieldLabelId(`${idPrefix}-labels`)}
            aria-describedby={settingsFieldHintId(`${idPrefix}-labels`)}
            placeholder={t_i18n("Add label…")}
            value={sync.labels}
            onChange={(labels) => set({ labels })}
            preserveCase
            suggestFromPlatformTags={false}
          />
        </SettingsField>
      </SettingsFieldGrid>

      <div className="space-y-2" data-testid="settings.organization.ticketing-status-map">
        <div className="space-y-1">
          <div className="flex items-center gap-1.5">
            <p className="content-base font-semibold text-default-primary">{t_i18n("Status mapping")}</p>
            <InfoTip content={<div className="max-w-xs content-compact">{info("status_map")}</div>} label={t_i18n("About this field")} />
          </div>
          <p className="content-compact text-default-secondary">
            {t_i18n("A ticket status name to the case ticket status. Read first; unmapped names follow the system's own categories.")}
          </p>
        </div>
        {statusRows.map(([name, status], index) => (
          <div key={index} className="flex items-center gap-2" data-testid="settings.organization.ticketing-status-row">
            <Input
              className="flex-1"
              aria-label={t_i18n("Ticket status name")}
              placeholder={t_i18n("Ready for QA")}
              value={name}
              onChange={(e) => setStatusRow(index, e.target.value, status)}
            />
            <SearchableSelect
              className="w-56 shrink-0"
              aria-label={t_i18n("Case ticket status")}
              searchable="auto"
              sort={false}
              options={CASE_TICKET_STATUSES.map((value) => ({ value, label: t_i18n(TICKET_STATUS_LABELS[value]) }))}
              value={status}
              onValueChange={(value) => setStatusRow(index, name, value)}
            />
            <Button variant="ghost" size="icon" aria-label={t_i18n("Remove")} onClick={() => removeStatusRow(index)}>
              <Icon name="trash-2" size={16} aria-hidden />
            </Button>
          </div>
        ))}
        <Button variant="secondary" className="gap-1.5" onClick={addStatusRow} disabled={"" in sync.status_map}>
          <Icon name="plus" size={16} aria-hidden /> {t_i18n("Map a status")}
        </Button>
      </div>

      {jira && (
        <div className="space-y-2" data-testid="settings.organization.ticketing-resolution-map">
          <div className="space-y-1">
            <div className="flex items-center gap-1.5">
              <p className="content-base font-semibold text-default-primary">{t_i18n("Resolution mapping")}</p>
              <InfoTip content={<div className="max-w-xs content-compact">{info("resolution_map")}</div>} label={t_i18n("About this field")} />
            </div>
            <p className="content-compact text-default-secondary">
              {t_i18n("A closed ticket's resolution name to the case ticket status. A ticket read Cancelled is detached from its case and never reopened.")}
            </p>
          </div>
          {resolutionRows.map(([name, status], index) => (
            <div key={index} className="flex items-center gap-2" data-testid="settings.organization.ticketing-resolution-row">
              <Input
                className="flex-1"
                aria-label={t_i18n("Ticket resolution name")}
                placeholder={t_i18n("Out of scope")}
                value={name}
                onChange={(e) => setResolutionRow(index, e.target.value, status)}
              />
              <SearchableSelect
                className="w-56 shrink-0"
                aria-label={t_i18n("Case ticket status")}
                searchable="auto"
                sort={false}
                options={CASE_TICKET_STATUSES.map((value) => ({ value, label: t_i18n(TICKET_STATUS_LABELS[value]) }))}
                value={status}
                onValueChange={(value) => setResolutionRow(index, name, value)}
              />
              <Button variant="ghost" size="icon" aria-label={t_i18n("Remove")} onClick={() => removeResolutionRow(index)}>
                <Icon name="trash-2" size={16} aria-hidden />
              </Button>
            </div>
          ))}
          <Button variant="secondary" className="gap-1.5" onClick={addResolutionRow} disabled={"" in sync.resolution_map}>
            <Icon name="plus" size={16} aria-hidden /> {t_i18n("Map a resolution")}
          </Button>
        </div>
      )}

      {jiraFields(true)}

      <SettingsSwitchField
        id={`${idPrefix}-done-retest`}
        label={t_i18n("Done asks for the re-test")}
        helper={t_i18n("A ticket moved to done starts the case's re-test; the case closes on the re-test, never on the ticket.")}
        info={info("done_retest")}
        checked={sync.done_starts_retest}
        onCheckedChange={(checked) => set({ done_starts_retest: checked })}
      />
      <SettingsSwitchField
        id={`${idPrefix}-due-sla`}
        label={t_i18n("Due date from the SLA")}
        helper={t_i18n("The ticket's due date is the case's SLA due date.")}
        info={info("due_sla")}
        checked={sync.due_date_from_sla}
        onCheckedChange={(checked) => set({ due_date_from_sla: checked })}
      />
      {sync.due_date_from_sla && (
        // A short number field takes one column, as "Devices seen within" (#5418 UX r1 B1).
        <SettingsFieldGrid>
          <SettingsField
            id={`${idPrefix}-breached-lead`}
            label={t_i18n("Lead after a breached SLA")}
            helper={t_i18n("In business days, {min} to {max}, after the ticket is opened, when the case's SLA is already past.", {
              min: BREACHED_LEAD_DAYS_MIN,
              max: BREACHED_LEAD_DAYS_MAX,
            })}
            error={
              leadInvalid && (leadLeft || showErrors)
                ? t_i18n("Enter a whole number from {min} to {max}.", { min: BREACHED_LEAD_DAYS_MIN, max: BREACHED_LEAD_DAYS_MAX })
                : undefined
            }
            info={info("breached_lead")}
          >
            <Input
              id={`${idPrefix}-breached-lead`}
              type="number"
              inputMode="numeric"
              min={BREACHED_LEAD_DAYS_MIN}
              max={BREACHED_LEAD_DAYS_MAX}
              step={1}
              aria-labelledby={settingsFieldLabelId(`${idPrefix}-breached-lead`)}
              aria-describedby={settingsFieldHintId(`${idPrefix}-breached-lead`)}
              value={leadText}
              onBlur={() => setLeadLeft(true)}
              onChange={(e) => {
                setLeadText(e.target.value);
                const lead = breachedLeadDaysOf(e.target.value);
                if (lead !== null) set({ breached_lead_days: lead });
              }}
            />
          </SettingsField>
        </SettingsFieldGrid>
      )}

      <CasesTicketingPolicy sync={sync} editing set={set} idPrefix={idPrefix} />
    </div>
  );
}
