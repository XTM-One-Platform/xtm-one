// SPDX-License-Identifier: Apache-2.0

/**
 * The Jira-only part of Settings > Organization > CTEM case sync (#4899): the project's own fields
 * set per case severity (`sync.field_map`, #4483) and the default assignee of new tickets
 * (`sync.assignee`). Read view: two tiles. Edit view: one row per mapped field (the
 * create-screen custom fields the backend reads from the project, each severity a pick among the
 * field's values, or text for a free field) and a searchable picker of the project's assignable
 * users. Part of the whole-profile form: nothing is written until the profile is saved; a refusal
 * of the save is drawn on the control it names.
 */
import { Icon } from "@filigran/design-system";
import { type ReactNode, useState } from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { InfoTip } from "@/components/ui/info-tip";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, SettingsFieldGrid, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { SettingsReadField } from "@/components/ui/settings-read-view";
import { Tip } from "@/components/ui/tooltip";
import { useTicketingSyncOptions } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useDebounce } from "@/hooks/useDebounce";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { CASE_SEVERITIES, type TicketingSync } from "@/lib/organization-profile";

import { type TicketingSyncRefusal, ticketingSyncRefusalText, ticketingSyncUnreadCause } from "./organization-ticketing-refusal";

/** @i18n-keys */
const JIRA_FIELD_INFO = {
  field_map:
    "A field of your Jira project set on every ticket from the case severity. Example: the project's Severity field set to 0 - Urgent impact for P1 cases. Used by the CTEM case sync on create and update. Empty: no project field is set.",
  assignee:
    "The Jira user every new ticket is assigned to. Example: the on-call engineer of the security team. Used by the CTEM case sync when it opens a ticket, never on an update. Empty: new tickets are unassigned.",
} as const;

/** The assignee search is sent once typing pauses this long, not on every keystroke. */
const USER_SEARCH_DEBOUNCE_MS = 300;

/** The fields and users of a new target are read once its project and record type stop changing this long (UX r3 B1, r4 B2 of #4918). */
const TARGET_DEBOUNCE_MS = 300;

/** At most this many project fields are mapped (the backend refuses more). */
const MAX_MAPPED_FIELDS = 10;

interface Props {
  sync: TicketingSync;
  /** The ticketing target being edited: the fields and users are read from it, saved or not. */
  target: { integration: string; project: string };
  editing: boolean;
  set: (patch: Partial<TicketingSync>) => void;
  idPrefix: string;
  /** The save refusal naming a field map entry or the assignee, drawn on that control. */
  refusal?: TicketingSyncRefusal | null;
  onRefusalClear?: () => void;
  /**
   * Read view: the card's full-width tiles, drawn between the default assignee (the last half-width
   * tile) and the project fields, so the half tiles stay in pairs and the wide ones come last (#5036).
   */
  wideTiles?: ReactNode;
  /** The saved assignee with the name the list resolved (#5394): shown while the user list has not named it. */
  savedAssignee?: { id: string; name: string | null } | null;
}

export function CasesTicketingJiraFields({ sync, target, editing, set, idPrefix, refusal = null, onRefusalClear, wideTiles, savedAssignee = null }: Props) {
  const { t_i18n } = useFormatter();
  const { count } = useNumberFormat();
  // The Jira options are an administrators-only read (#4899): a reader of CTEM > Cases > Configuration (#5131) sees
  // the saved values, never a 403.
  const { isAdmin } = useAuth();
  const [userQuery, setUserQuery] = useState("");
  const searchedUsers = useDebounce(userQuery.trim(), USER_SEARCH_DEBOUNCE_MS);
  const settledProject = useDebounce(target.project, TARGET_DEBOUNCE_MS);
  const settledRecordType = useDebounce(sync.record_type, TARGET_DEBOUNCE_MS);
  const options = useTicketingSyncOptions(
    { integration: target.integration, project: settledProject, record_type: settledRecordType, assignee: sync.assignee },
    searchedUsers,
    isAdmin,
  );
  // While the target's read has not answered (a project or record type still typed, or its first read
  // pending), the card says it is reading and keeps the picker shapes: the not-read wording comes only
  // from an answer or a failure (UX r3 B1, r4 B2 of #4918). A new assignee or user search of the same
  // target keeps the previous answer on screen (placeholder data), so it never reads as Loading (r4 B1).
  // A reader never reads the options: no Loading that never ends, the saved values are said as not read.
  const reading = isAdmin && (settledProject !== target.project || settledRecordType !== sync.record_type || options.isPending);
  const fields = reading ? null : (options.data?.fields ?? null);
  // Never a raw Jira id where a person reads (UX r1 B1 of #4918): a name not read is a named state.
  const fieldName = (fieldId: string) =>
    reading
      ? t_i18n("Loading…")
      : (fields?.[fieldId]?.name ?? (fields ? t_i18n("Field not on the project's create screen") : t_i18n("Jira field, name not read")));
  const users = reading ? [] : (options.data?.users ?? []);
  // The picked user's name comes from the user list first; the read's assignee_name only from an answer
  // for this assignee, never from the placeholder of the previous one (UX r4 B1 of #4918).
  const assigneeName = reading
    ? t_i18n("Loading…")
    : users.find((user) => user.account_id === sync.assignee)?.name ||
      (!options.isPlaceholderData && options.data?.assignee_name) ||
      (savedAssignee?.id === sync.assignee ? savedAssignee.name : null) ||
      t_i18n("Jira user, name not read");
  const mapped = Object.entries(sync.field_map);
  const clear = () => onRefusalClear?.();

  if (!editing) {
    const fieldLine = mapped.length
      ? mapped
          .map(([fieldId, values]) => `${fieldName(fieldId)}: ${CASE_SEVERITIES.filter((s) => values[s]).map((s) => `${s} → ${values[s]}`).join(", ")}`)
          .join(" · ")
      : t_i18n("No project field is set");
    return (
      <>
        <SettingsReadField label={t_i18n("Default assignee")} info={t_i18n(JIRA_FIELD_INFO.assignee)} value={sync.assignee ? assigneeName : t_i18n("Unassigned")} />
        {wideTiles}
        <SettingsReadField label={t_i18n("Project fields by severity")} info={t_i18n(JIRA_FIELD_INFO.field_map)} value={fieldLine} wide />
      </>
    );
  }

  const cause = reading ? null : ticketingSyncUnreadCause(options.data, options.isError, t_i18n);
  // The field id is a second line only to tell apart two fields of one name.
  const names = Object.values(fields ?? {}).map((field) => field.name);
  const fieldOptions = Object.entries(fields ?? {}).map(([value, field]) => ({
    value,
    label: field.name,
    description: names.filter((name) => name === field.name).length > 1 ? value : undefined,
  }));
  const setField = (fieldId: string, values: Record<string, string>) => {
    clear();
    set({ field_map: { ...sync.field_map, [fieldId]: values } });
  };
  const renameField = (from: string, to: string) => {
    clear();
    set({ field_map: Object.fromEntries(mapped.map(([fieldId, values]) => (fieldId === from ? [to, {}] : [fieldId, values]))) });
  };
  const removeField = (fieldId: string) => {
    clear();
    set({ field_map: Object.fromEntries(mapped.filter(([id]) => id !== fieldId)) });
  };
  // While reading, every field name reads Loading: the remove button is named by its row (UX r4 B3 of #4918).
  const removeLabel = (fieldId: string, rowIndex: number) =>
    reading ? t_i18n("Remove mapped field {row}", { row: count(rowIndex + 1) }) : t_i18n("Remove {name}", { name: fieldName(fieldId) });
  const free = fieldOptions.find((option) => !(option.value in sync.field_map));
  const mapBlocked = reading
    ? t_i18n("Reading the project's fields…")
    : !fields
      ? t_i18n("No field to map: the project's fields were not read.")
      : mapped.length >= MAX_MAPPED_FIELDS
        ? t_i18n("{count, plural, one {At most # field can be mapped.} other {At most # fields can be mapped.}}", { count: MAX_MAPPED_FIELDS })
        : !free
          ? t_i18n("Every field of the create screen is mapped.")
          : null;
  const userOptions = [
    ...(sync.assignee && !users.some((user) => user.account_id === sync.assignee) ? [{ value: sync.assignee, label: assigneeName }] : []),
    ...users.map((user) => ({ value: user.account_id, label: user.name })),
  ];
  const assigneeRefused = refusal?.setting === "assignee";

  return (
    <>
      <div className="space-y-2" data-testid="settings.organization.ticketing-field-map">
        <div className="space-y-1">
          <div className="flex items-center gap-1.5">
            <p className="content-base font-semibold text-default-primary">{t_i18n("Project fields by severity")}</p>
            <InfoTip content={<div className="max-w-xs content-compact">{t_i18n(JIRA_FIELD_INFO.field_map)}</div>} label={t_i18n("About this field")} />
          </div>
          <p className="content-compact text-default-secondary">{t_i18n("A field of the Jira project's create screen, set on every ticket from the case severity.")}</p>
          {cause && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1" data-testid="settings.organization.ticketing-options-cause">
              <p className="content-compact text-feedback-error-primary">{cause.text}</p>
              {cause.integrations && (
                <Link to="/integrations" className="content-compact underline text-accent">
                  {t_i18n("Open Integrations")}
                </Link>
              )}
              <Button variant="ghost" size="sm" onClick={() => void options.refetch()}>
                {t_i18n("Retry")}
              </Button>
            </div>
          )}
        </div>
        {mapped.map(([fieldId, values], rowIndex) => {
          const field = fields?.[fieldId];
          const rowRefused = refusal?.setting === "field_map" && refusal.fieldId === fieldId;
          const fieldRefused = rowRefused && !refusal?.severity;
          const rowId = `${idPrefix}-field-${fieldId}`;
          return (
            <div key={fieldId} className="space-y-2 rounded-md border border-elevation-subtle p-3" data-testid="settings.organization.ticketing-field-row">
              <div className="flex items-start gap-2">
                <SettingsField id={rowId} label={t_i18n("Jira field")} info={t_i18n(JIRA_FIELD_INFO.field_map)} error={fieldRefused && refusal ? ticketingSyncRefusalText(refusal, t_i18n) : undefined} className="flex-1">
                  <SearchableSelect
                    id={rowId}
                    aria-labelledby={settingsFieldLabelId(rowId)}
                    aria-invalid={fieldRefused || undefined}
                    disabled={reading}
                    options={[...(field ? [] : [{ value: fieldId, label: fieldName(fieldId), disabled: true }]), ...fieldOptions.filter((option) => option.value === fieldId || !(option.value in sync.field_map))]}
                    value={fieldId}
                    onValueChange={(value) => renameField(fieldId, value)}
                  />
                </SettingsField>
                <Button variant="ghost" size="icon" className="mt-6" aria-label={removeLabel(fieldId, rowIndex)} onClick={() => removeField(fieldId)}>
                  <Icon name="trash-2" size={16} aria-hidden />
                </Button>
              </div>
              <SettingsFieldGrid>
                {CASE_SEVERITIES.map((severity, index) => {
                  const id = `${rowId}-${severity}`;
                  // An odd last severity spans the row, never beside an empty cell (#5036).
                  const alone = CASE_SEVERITIES.length % 2 === 1 && index === CASE_SEVERITIES.length - 1;
                  const valueRefused = rowRefused && refusal?.severity === severity;
                  const value = values[severity] ?? "";
                  return (
                    <SettingsField
                      key={severity}
                      wide={alone}
                      id={id}
                      label={t_i18n("Value for {severity} cases", { severity })}
                      helper={t_i18n("Empty: the field is not set.")}
                      info={t_i18n(JIRA_FIELD_INFO.field_map)}
                      error={valueRefused && refusal ? ticketingSyncRefusalText(refusal, t_i18n) : undefined}
                    >
                      {field?.values ? (
                        <SearchableSelect
                          id={id}
                          aria-labelledby={settingsFieldLabelId(id)}
                          aria-describedby={settingsFieldHintId(id)}
                          aria-invalid={valueRefused || undefined}
                          // Searchable: the combobox draws its clear button inside the trigger, as the
                          // assignee picker does, so set and empty values align (UX r1 B3 of #4918).
                          sort={false}
                          clearable
                          placeholder={t_i18n("Not set")}
                          options={[
                            ...(value && !field.values.includes(value) ? [{ value, label: value, disabled: true }] : []),
                            ...field.values.map((option) => ({ value: option, label: option })),
                          ]}
                          value={value}
                          onValueChange={(picked) => setField(fieldId, { ...values, [severity]: picked })}
                        />
                      ) : reading ? (
                        // Still reading the field's values: the picker shape stays, disabled, the stored value in it.
                        <SearchableSelect
                          id={id}
                          aria-labelledby={settingsFieldLabelId(id)}
                          aria-describedby={settingsFieldHintId(id)}
                          disabled
                          sort={false}
                          clearable
                          placeholder={t_i18n("Loading…")}
                          options={value ? [{ value, label: value }] : []}
                          value={value}
                          onValueChange={() => undefined}
                        />
                      ) : (
                        <Input
                          id={id}
                          aria-labelledby={settingsFieldLabelId(id)}
                          aria-describedby={settingsFieldHintId(id)}
                          aria-invalid={valueRefused || undefined}
                          value={value}
                          onChange={(e) => setField(fieldId, { ...values, [severity]: e.target.value })}
                        />
                      )}
                    </SettingsField>
                  );
                })}
              </SettingsFieldGrid>
            </div>
          );
        })}
        <Tip content={mapBlocked} wrap="auto">
          <Button variant="secondary" className="gap-1.5" disabled={!!mapBlocked} onClick={() => free && setField(free.value, {})}>
            <Icon name="plus" size={16} aria-hidden /> {t_i18n("Map a field")}
          </Button>
        </Tip>
      </div>

      {/* One field alone on its row: full width, never beside an empty cell (#5036). */}
      <SettingsFieldGrid>
        <SettingsField
          wide
          id={`${idPrefix}-assignee`}
          label={t_i18n("Default assignee")}
          helper={t_i18n("New tickets are assigned to this Jira user. Empty: unassigned.")}
          info={t_i18n(JIRA_FIELD_INFO.assignee)}
          error={assigneeRefused && refusal ? ticketingSyncRefusalText(refusal, t_i18n) : undefined}
        >
          <SearchableSelect
            id={`${idPrefix}-assignee`}
            aria-labelledby={settingsFieldLabelId(`${idPrefix}-assignee`)}
            aria-describedby={settingsFieldHintId(`${idPrefix}-assignee`)}
            aria-invalid={assigneeRefused || undefined}
            // The users are read with the project's fields: the picker waits with the other pickers (UX r4 A2).
            disabled={reading}
            clearable
            placeholder={t_i18n("Unassigned")}
            emptyMessage={t_i18n("No assignable user matches")}
            onSearchChange={setUserQuery}
            options={userOptions}
            value={sync.assignee}
            onValueChange={(value) => {
              clear();
              set({ assignee: value });
            }}
          />
        </SettingsField>
      </SettingsFieldGrid>
    </>
  );
}
