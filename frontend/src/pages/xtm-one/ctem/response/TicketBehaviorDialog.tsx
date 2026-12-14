// SPDX-License-Identifier: Apache-2.0

/**
 * The edit dialog of one ticket behaviour (#5258, dev-docs/ctem-ticketing.md section 1bis): the same form for
 * every row, the Default included. Where the tickets are opened (the integration, its project or repository),
 * the owning team (never on the Default, each team at most once), then the full ticket behaviour and the ticket
 * eligibility (CasesTicketingSync, the form the profile card used to draw). Save checks the target with its
 * credential on the server; a refused project or Jira field is drawn on its control.
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, SettingsFieldGrid, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useIntegrationElements, useIntegrations } from "@/hooks/api/useIntegrationApi";
import { type RepositoryMode, type TicketBehavior, type TicketBehaviorFields, useSaveTicketBehavior } from "@/hooks/api/useTicketBehaviorsApi";
import { useFormatter } from "@/i18n";
import { cleanTicketingSync, isSupportedRecordType, TICKETING_PROJECT_ELEMENT, ticketingSyncOf } from "@/lib/organization-profile";
import { CasesTicketingSync } from "@/pages/settings/CasesTicketingSync";
import {
  type TicketingRefusal,
  type TicketingSyncRefusal,
  ticketingRefusalOf,
  ticketingRefusalText,
  ticketingSyncRefusalOf,
} from "@/pages/settings/organization-ticketing-refusal";

/** A non-empty sentinel for "no choice" in a picker, stored as "" (UX r1 B6 of #5199). */
const NONE = "__none__";

/** Where a GitHub behaviour files, by its repository mode. @i18n-keys */
export const REPOSITORY_MODE_LABELS = {
  fixed: "This repository",
  finding: "The repository the finding is on",
} as const satisfies Record<RepositoryMode, string>;

/** The info bubble of each field. @i18n-keys */
const FIELD_INFO = {
  owner_group: "The team whose cases open their tickets with this behaviour. Each team has at most one behaviour; a case of another team takes the Default.",
  integration: "The connected Jira, ServiceNow or GitHub integration the tickets are opened in. Empty on the Default: cases stay in XTM One.",
  project: "Where the tickets are opened: a Jira project key or a ServiceNow assignment group. Example: SEC. Checked on save.",
  repository_mode: "One fixed GitHub repository, or the repository each finding is on.",
  repository: "The GitHub repository the issues are opened in, as owner/name. Example: acme/infra.",
} as const;

/** The help line of each field. @i18n-keys */
const FIELD_HELPER = {
  owner_group: "Required. Teams that already have a behaviour are not listed.",
  integration: "Required, except on an empty Default.",
  project: "A Jira project key or a ServiceNow group.",
  repository_mode: "Where each issue is opened.",
  repository: "owner/name",
} as const;

/** The fields of a stored behaviour, or of a new team behaviour. */
export function fieldsOf(behavior: TicketBehavior | null): TicketBehaviorFields {
  return {
    name: behavior?.name ?? "",
    owner_group_id: behavior?.owner_group_id ?? null,
    integration: behavior?.integration ?? "",
    project: behavior?.project ?? "",
    repository_mode: behavior?.repository_mode ?? "fixed",
    repository: behavior?.repository ?? "",
    sync: ticketingSyncOf(behavior?.sync),
  };
}

/** What the dialog refuses before saving, as an i18n key, or null when it may save. */
export function draftProblem(draft: TicketBehaviorFields, isDefault: boolean, provider: string): string | null {
  if (!isDefault && !draft.owner_group_id) return "Pick the team this behaviour is for.";
  const empty = !draft.integration.trim();
  if (empty) return isDefault ? null : "Pick the integration the tickets are opened in.";
  if (provider === "github") return draft.repository_mode === "fixed" && !draft.repository.trim() ? "Name the repository the issues are opened in." : null;
  return draft.project.trim() ? null : "Pick the project the tickets are opened in.";
}

interface Props {
  /** The behaviour edited, or null for a new team behaviour. */
  behavior: TicketBehavior | null;
  /** The teams that already have a behaviour (hidden from the team picker, the edited one kept). */
  takenTeams: readonly string[];
  open: boolean;
  onClose: () => void;
  onSaved: (message: string) => void;
}

export function TicketBehaviorDialog({ behavior, takenTeams, open, onClose, onSaved }: Props) {
  const { t_i18n } = useFormatter();
  const save = useSaveTicketBehavior();
  const isDefault = behavior?.is_default ?? false;
  const [draft, setDraft] = useState<TicketBehaviorFields>(() => fieldsOf(behavior));
  const [checked, setChecked] = useState(false);
  const [refusal, setRefusal] = useState<TicketingRefusal | null>(null);
  const [syncRefusal, setSyncRefusal] = useState<TicketingSyncRefusal | null>(null);
  const [failure, setFailure] = useState("");
  // #5410 UX r1 B2: a ticket behaviour field the save would refuse (the breached lead) holds Save.
  const [syncInvalid, setSyncInvalid] = useState(false);
  const { data: integrations = [] } = useIntegrations();
  const { data: groups = [] } = useGroups();
  const ticketingIntegrations = integrations.filter((i) => i.provider in TICKETING_PROJECT_ELEMENT);
  const integration = ticketingIntegrations.find((i) => i.id === draft.integration || i.provider === draft.integration);
  const provider = integration?.provider ?? "";
  const projects = useIntegrationElements(integration && provider !== "github" ? integration.id : "", integration ? TICKETING_PROJECT_ELEMENT[provider] : "");
  const projectOptions = projects.data?.elements ?? [];
  const set = (patch: Partial<TicketBehaviorFields>) => setDraft((previous) => ({ ...previous, ...patch }));
  const problem = draftProblem(draft, isDefault, provider);
  const recordTypeBad = Boolean(draft.integration) && !isSupportedRecordType(provider, draft.sync.record_type);
  const teamOptions = groups
    .filter((g) => !takenTeams.includes(g.id) || g.id === behavior?.owner_group_id)
    .map((g) => ({ value: g.id, label: g.name }));
  const id = "ctem-ticket-behavior";
  // A group title and its line, the same heading as Ticket eligibility (UX r1 B3).
  const groupHeading = (title: string, line: string) => (
    <div className="space-y-1">
      <p className="content-base font-semibold text-default-primary">{title}</p>
      <p className="content-compact text-default-secondary">{line}</p>
    </div>
  );

  const onSave = () => {
    setChecked(true);
    if (problem || recordTypeBad || syncInvalid) return;
    const team = groups.find((g) => g.id === draft.owner_group_id);
    const fields: TicketBehaviorFields = {
      ...draft,
      name: isDefault ? "" : (team?.name ?? draft.name).trim(),
      integration: draft.integration.trim(),
      project: provider === "github" ? "" : draft.project.trim(),
      repository: provider === "github" && draft.repository_mode === "fixed" ? draft.repository.trim() : "",
      repository_mode: provider === "github" ? draft.repository_mode : "fixed",
      sync: cleanTicketingSync(draft.sync),
    };
    setFailure("");
    save.mutate(
      { id: behavior?.id ?? null, fields, revision: behavior?.revision ?? null },
      {
        onSuccess: () => onSaved(behavior ? t_i18n("Ticket behaviour saved. The next case sync uses it.") : t_i18n("Ticket behaviour added. The next case sync uses it.")),
        onError: (err) => {
          const project = ticketingRefusalOf(err);
          const sync = ticketingSyncRefusalOf(err);
          setRefusal(project);
          setSyncRefusal(sync);
          if (!project && !sync) {
            const detail = (err as { detail?: { message?: unknown } | string } | null)?.detail;
            setFailure(typeof detail === "string" ? detail : typeof detail?.message === "string" ? detail.message : err.message);
          }
        },
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent size="lg" data-testid="ctem-ticket-behavior-dialog">
        <DialogHeader>
          <DialogTitle>
            {isDefault ? t_i18n("Edit the Default behaviour") : behavior ? t_i18n("Edit the behaviour of {team}", { team: behavior.owner_group_name || behavior.name }) : t_i18n("Add a behavior")}
          </DialogTitle>
          <DialogDescription>
            {isDefault
              ? t_i18n("Used by every case whose owning team has no behaviour of its own. Without an integration, those cases stay in XTM One.")
              : t_i18n("Used by every case this team owns: where its ticket is opened and how the ticket behaves.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {groupHeading(t_i18n("Ticketing target"), t_i18n("Where the tickets of these cases are opened."))}
          <SettingsFieldGrid>
            {!isDefault && (
              <SettingsField
                id={`${id}-team`}
                label={t_i18n("Owning team")}
                required
                helper={t_i18n(FIELD_HELPER.owner_group)}
                info={t_i18n(FIELD_INFO.owner_group)}
                error={checked && !draft.owner_group_id ? t_i18n("Pick the team this behaviour is for.") : undefined}
              >
                <SearchableSelect
                  id={`${id}-team`}
                  aria-labelledby={settingsFieldLabelId(`${id}-team`)}
                  aria-describedby={settingsFieldHintId(`${id}-team`)}
                  searchable="auto"
                  placeholder={t_i18n("Search a team")}
                  options={teamOptions}
                  value={draft.owner_group_id ?? ""}
                  onValueChange={(value) => set({ owner_group_id: value || null })}
                />
              </SettingsField>
            )}
            <SettingsField id={`${id}-integration`} label={t_i18n("Ticketing integration")} required={!isDefault} helper={t_i18n(FIELD_HELPER.integration)} info={t_i18n(FIELD_INFO.integration)}>
              <SearchableSelect
                id={`${id}-integration`}
                aria-labelledby={settingsFieldLabelId(`${id}-integration`)}
                aria-describedby={settingsFieldHintId(`${id}-integration`)}
                searchable="auto"
                pinned={isDefault ? [{ value: NONE, label: t_i18n("Not set: cases stay in XTM One") }] : []}
                options={[
                  ...(draft.integration && !integration ? [{ value: draft.integration, label: t_i18n("Integration no longer available") }] : []),
                  ...ticketingIntegrations.map((i) => ({ value: i.id, label: i.name })),
                ]}
                value={draft.integration || (isDefault ? NONE : "")}
                onValueChange={(value) => {
                  setRefusal(null);
                  set({ integration: value === NONE ? "" : value, project: "", repository: "" });
                }}
              />
            </SettingsField>
            {provider === "github" ? (
              <>
                <SettingsField id={`${id}-mode`} label={t_i18n("Files in")} helper={t_i18n(FIELD_HELPER.repository_mode)} info={t_i18n(FIELD_INFO.repository_mode)}>
                  <SearchableSelect
                    id={`${id}-mode`}
                    aria-labelledby={settingsFieldLabelId(`${id}-mode`)}
                    aria-describedby={settingsFieldHintId(`${id}-mode`)}
                    sort={false}
                    options={(Object.keys(REPOSITORY_MODE_LABELS) as RepositoryMode[]).map((value) => ({ value, label: t_i18n(REPOSITORY_MODE_LABELS[value]) }))}
                    value={draft.repository_mode}
                    onValueChange={(value) => set({ repository_mode: value as RepositoryMode })}
                  />
                </SettingsField>
                {draft.repository_mode === "fixed" && (
                  <SettingsField
                    id={`${id}-repository`}
                    label={t_i18n("Repository")}
                    required
                    helper={t_i18n(FIELD_HELPER.repository)}
                    info={t_i18n(FIELD_INFO.repository)}
                    error={refusal ? ticketingRefusalText(refusal, t_i18n) : checked && problem && !draft.repository.trim() ? t_i18n(problem) : undefined}
                  >
                    <Input
                      id={`${id}-repository`}
                      aria-labelledby={settingsFieldLabelId(`${id}-repository`)}
                      aria-describedby={settingsFieldHintId(`${id}-repository`)}
                      placeholder="acme/infra"
                      value={draft.repository}
                      onChange={(e) => {
                        setRefusal(null);
                        set({ repository: e.target.value });
                      }}
                    />
                  </SettingsField>
                )}
              </>
            ) : (
              draft.integration && (
                <SettingsField
                  id={`${id}-project`}
                  label={t_i18n("Ticketing project")}
                  required
                  helper={t_i18n(FIELD_HELPER.project)}
                  info={t_i18n(FIELD_INFO.project)}
                  error={refusal ? ticketingRefusalText(refusal, t_i18n) : checked && problem && !draft.project.trim() ? t_i18n(problem) : undefined}
                >
                  {projectOptions.length > 0 ? (
                    <SearchableSelect
                      id={`${id}-project`}
                      aria-labelledby={settingsFieldLabelId(`${id}-project`)}
                      aria-describedby={settingsFieldHintId(`${id}-project`)}
                      searchable="auto"
                      aria-invalid={refusal ? true : undefined}
                      options={[
                        ...(draft.project && !projectOptions.some((p) => p.id === draft.project) ? [{ value: draft.project, label: draft.project }] : []),
                        ...projectOptions.map((p) => ({ value: p.id, label: p.name })),
                      ]}
                      value={draft.project}
                      onValueChange={(value) => {
                        setRefusal(null);
                        set({ project: value });
                      }}
                    />
                  ) : (
                    <Input
                      id={`${id}-project`}
                      aria-labelledby={settingsFieldLabelId(`${id}-project`)}
                      aria-describedby={settingsFieldHintId(`${id}-project`)}
                      placeholder="SEC"
                      aria-invalid={refusal ? true : undefined}
                      value={draft.project}
                      onChange={(e) => {
                        setRefusal(null);
                        set({ project: e.target.value });
                      }}
                    />
                  )}
                </SettingsField>
              )
            )}
          </SettingsFieldGrid>
          {draft.integration && groupHeading(t_i18n("Ticket behaviour"), t_i18n("How each ticket is filed and followed: its type, labels, priority, assignee and statuses."))}
          {draft.integration && (
            <CasesTicketingSync
              idPrefix={`${id}-sync`}
              sync={draft.sync}
              provider={provider}
              editing
              onChange={(sync) => set({ sync })}
              target={{ integration: draft.integration, project: draft.project }}
              syncRefusal={syncRefusal}
              onSyncRefusalClear={() => setSyncRefusal(null)}
              showErrors={checked}
              onInvalidChange={setSyncInvalid}
              savedAssignee={behavior ? { id: ticketingSyncOf(behavior.sync).assignee, name: behavior.assignee_name ?? null } : null}
            />
          )}
          {failure && (
            <p className="content-compact text-feedback-error-primary" role="alert" data-testid="ctem-ticket-behavior-dialog.failure">
              {failure}
            </p>
          )}
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            <span>{t_i18n("Cancel")}</span>
          </Button>
          <Button onClick={onSave} disabled={save.isPending} data-testid="ctem-ticket-behavior-dialog.save">
            <span>{save.isPending ? t_i18n("Saving…") : t_i18n("Save")}</span>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
