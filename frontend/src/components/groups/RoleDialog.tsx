// SPDX-License-Identifier: Apache-2.0

/**
 * "New role" and "Edit role" (#4093): a role's name, description, capabilities and the
 * groups that carry it. One dialog, one save: the role first, then its groups.
 * The Administrator role keeps every capability (the server refuses less), so its
 * capability boxes are drawn checked and read-only.
 */
import { useState } from "react";
import { Checkbox, Spinner, Textarea } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { MultiSelect } from "@/components/ui/multi-select";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useCreateRole, useSetRoleGroups, useUpdateRole } from "@/hooks/api/useRoleApi";
import { useFormatter } from "@/i18n";
import { CAPABILITIES, CAPABILITY_HINTS, CAPABILITY_LABELS, type Capability } from "@/lib/capabilities";
import type { Role } from "@/types";

interface RoleForm {
  name: string;
  description: string;
  capabilities: string[];
  groupIds: string[];
}

function formOf(role: Role | null): RoleForm {
  if (!role) return { name: "", description: "", capabilities: ["chat.use"], groupIds: [] };
  return { name: role.name, description: role.description ?? "", capabilities: [...role.capabilities], groupIds: [...role.group_ids] };
}

export function RoleDialog({ role, open, onOpenChange }: { role: Role | null; open: boolean; onOpenChange: (open: boolean) => void }) {
  const { t_i18n } = useFormatter();
  const { data: groups } = useGroups();
  const createRole = useCreateRole();
  const updateRole = useUpdateRole();
  const setGroups = useSetRoleGroups();
  const [form, setForm] = useState<RoleForm>(() => formOf(role));
  const [submitted, setSubmitted] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  // The role a first save created: a retry after its group assignment failed
  // updates it instead of creating a second role of the same name.
  const [created, setCreated] = useState<Role | null>(null);
  const locked = role?.builtin_key === "administrator";
  const saving = createRole.isPending || updateRole.isPending || setGroups.isPending;
  const nameError = submitted && !form.name.trim() ? t_i18n("Give the role a name.") : undefined;

  const update = (patch: Partial<RoleForm>) => {
    setRefusal(null);
    setForm((prev) => ({ ...prev, ...patch }));
  };

  const toggleCapability = (capability: Capability, on: boolean) =>
    update({ capabilities: on ? [...form.capabilities, capability] : form.capabilities.filter((c) => c !== capability) });

  const save = async () => {
    setSubmitted(true);
    if (!form.name.trim()) {
      document.getElementById("role-name")?.focus();
      return;
    }
    const body = { name: form.name.trim(), description: form.description.trim() || null, capabilities: form.capabilities };
    try {
      const existing = role ?? created;
      const saved = existing ? await updateRole.mutateAsync({ id: existing.id, ...body }) : await createRole.mutateAsync(body);
      if (!existing) setCreated(saved);
      const before = [...(existing?.group_ids ?? [])].sort().join(",");
      if ([...form.groupIds].sort().join(",") !== before) {
        await setGroups.mutateAsync({ id: saved.id, groupIds: form.groupIds });
      }
      onOpenChange(false);
    } catch (err) {
      setRefusal(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] max-w-xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{role ? t_i18n("Edit role") : t_i18n("New role")}</DialogTitle>
          <DialogDescription>
            {t_i18n("A role says what the members of its groups may create. A person in several groups gets every capability of their roles.")}
          </DialogDescription>
        </DialogHeader>

        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <SettingsField
            id="role-name"
            required
            label={t_i18n("Name")}
            helper={t_i18n("Shown on the Roles page and on the groups that carry the role.")}
            error={nameError}
          >
            <Input
              id="role-name"
              aria-label={t_i18n("Name")}
              aria-required
              autoFocus
              value={form.name}
              maxLength={100}
              onChange={(e) => update({ name: e.target.value })}
              placeholder={t_i18n("e.g. AI user")}
              aria-invalid={!!nameError}
              aria-describedby={settingsFieldHintId("role-name")}
            />
          </SettingsField>

          <SettingsField id="role-description" label={t_i18n("Description (optional)")} helper={t_i18n("Who the role is for, in a sentence.")}>
            <Textarea
              id="role-description"
              rows={2}
              maxLength={2000}
              value={form.description}
              onChange={(e) => update({ description: e.target.value })}
              aria-describedby={settingsFieldHintId("role-description")}
            />
          </SettingsField>

          <fieldset className="space-y-2" aria-describedby="role-capabilities-hint">
            <legend className="content-base font-medium text-default-primary">{t_i18n("Capabilities")}</legend>
            <p id="role-capabilities-hint" className="content-compact text-default-secondary">
              {locked
                ? t_i18n("The Administrator role always carries every capability.")
                : t_i18n("What the members may do. Anything left unchecked is hidden from them and refused by the server.")}
            </p>
            <ul className="space-y-2">
              {CAPABILITIES.map((capability) => (
                <li key={capability} className="space-y-0.5">
                  <Checkbox
                    id={`role-capability-${capability}`}
                    label={t_i18n(CAPABILITY_LABELS[capability])}
                    checked={locked || form.capabilities.includes(capability)}
                    disabled={locked}
                    onCheckedChange={(checked) => toggleCapability(capability, checked === true)}
                  />
                  <p className="pl-6 content-compact text-default-secondary">{t_i18n(CAPABILITY_HINTS[capability])}</p>
                </li>
              ))}
            </ul>
          </fieldset>

          <SettingsField
            id="role-groups"
            label={t_i18n("Groups")}
            helper={t_i18n("The members of these groups get the role. A person in no group with a role gets the platform default role.")}
          >
            <MultiSelect
              id="role-groups"
              options={(groups ?? []).map((g) => ({ value: g.id, label: g.name }))}
              selected={form.groupIds}
              onChange={(next) => update({ groupIds: next })}
              placeholder={t_i18n("No group")}
              aria-label={t_i18n("Groups")}
              aria-describedby={settingsFieldHintId("role-groups")}
              searchPlaceholder={t_i18n("Search groups...")}
              emptyOptionsLabel={t_i18n("No groups yet")}
              noMatchLabel={t_i18n("No match")}
            />
          </SettingsField>

          {refusal && <RefusalAlert message={t_i18n("The role could not be saved.")} detail={refusal} detailOpen />}

          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="secondary" onClick={() => onOpenChange(false)}>
              {t_i18n("Cancel")}
            </Button>
            <Button type="submit" className="gap-1.5" disabled={saving} aria-busy={saving || undefined}>
              {saving && <Spinner size="sm" tone="inherit" />}
              {role ? t_i18n("Save") : t_i18n("Create role")}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
