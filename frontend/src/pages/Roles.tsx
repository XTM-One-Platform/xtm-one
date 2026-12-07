// SPDX-License-Identifier: Apache-2.0

/**
 * Roles (#4093): what the members of each group may create. A role is a set of
 * capabilities carried by groups; a person gets the union of their groups' roles,
 * else the platform default role. Administrators hold every capability.
 * Administrators only (`GET /roles`); the server enforces every capability.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { NavFamilyHeader } from "@/components/layout/NavFamilyHeader";
import { RoleDialog } from "@/components/groups/RoleDialog";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useDeleteRole, useRoles, useSetDefaultRole } from "@/hooks/api/useRoleApi";
import { useFormatter } from "@/i18n";
import { CAPABILITIES, CAPABILITY_LABELS } from "@/lib/capabilities";
import type { Role } from "@/types";

const DEFAULT_SORT = { key: "name", direction: "asc" } as const;
// Search, filters, sort and page in the URL, the page size kept per user (design standards s.3), as Groups.
const URL_KEY = "r_";
const STORAGE_KEY = "roles";

export default function Roles() {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { data, isLoading, isError, refetch } = useRoles();
  const { data: groups } = useGroups();
  const deleteRole = useDeleteRole();
  const setDefault = useSetDefaultRole();
  const [ConfirmEl, confirm] = useConfirm();
  const [editing, setEditing] = useState<Role | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const groupName = new Map((groups ?? []).map((g) => [g.id, g.name]));
  const roles = data?.roles ?? [];

  const openDialog = (role: Role | null) => {
    setEditing(role);
    setDialogOpen(true);
  };

  const makeDefault = (role: Role) =>
    setDefault.mutate(role.id, {
      onSuccess: () => toast({ title: t_i18n("{name} is the platform default role", { name: role.name }), variant: "success" }),
      onError: (err) => toast({ title: t_i18n("The default role could not be changed"), description: err.message, variant: "error" }),
    });

  const remove = async (role: Role) => {
    const ok = await confirm({
      title: "Delete role",
      description: t_i18n('Delete the role "{name}"? The members of its groups lose its capabilities.', { name: role.name }),
      confirmLabel: "Delete",
    });
    if (!ok) return;
    deleteRole.mutate(role.id, {
      onError: (err) => toast({ title: t_i18n("The role could not be deleted"), description: err.message, variant: "error" }),
    });
  };

  const capabilitiesText = (role: Role) =>
    role.capabilities.length === CAPABILITIES.length
      ? t_i18n("Every capability")
      : role.capabilities.length === 0
        ? t_i18n("None")
        : CAPABILITIES.filter((c) => role.capabilities.includes(c)).map((c) => t_i18n(CAPABILITY_LABELS[c])).join(", ");

  const groupsText = (role: Role) => role.group_ids.map((id) => groupName.get(id) ?? id).join(", ");

  const columns: DataTableColumn<Role>[] = [
    {
      key: "name",
      header: "Name",
      cell: (r) => (
        <span className="flex min-w-0 items-center gap-2">
          <TruncatedText text={r.name} className="min-w-0 max-w-[12rem] font-medium" />
          {r.builtin_key && (
            <Badge variant="outline" className="shrink-0 whitespace-nowrap">
              {t_i18n("Built-in")}
            </Badge>
          )}
          {r.platform_default && (
            <Badge variant="secondary" className="shrink-0 whitespace-nowrap">
              {t_i18n("Platform default")}
            </Badge>
          )}
        </span>
      ),
      sortValue: (r) => r.name.toLowerCase(),
      csv: (r) => r.name,
    },
    {
      key: "capabilities",
      header: "Capabilities",
      cell: (r) => <TruncatedText text={capabilitiesText(r)} className="max-w-[16rem] text-default-secondary" />,
      sortValue: (r) => r.capabilities.length,
      csv: (r) => r.capabilities.join(" "),
    },
    {
      key: "groups",
      header: "Groups",
      cell: (r) => <TruncatedText text={groupsText(r) || "-"} className="max-w-[20rem] text-default-secondary" />,
      sortValue: (r) => r.group_ids.length,
      csv: (r) => groupsText(r),
      // Hidden under a 56rem table (1080 px screens), brought back from Columns: with group
      // names the four columns needed 896 to 1008 px of an 850 px card (UX round 1 B2 on #4105).
      hideBelow: "4xl",
      hideable: true,
    },
    {
      key: "actions",
      header: "Actions",
      align: "right",
      // Its buttons never open the row's edit dialog under their own confirm.
      interactive: true,
      cell: (r) => (
        // Two 32 px icon buttons with their tooltip: the text buttons took 230 px in es at
        // 1080 and pushed the table past its card (UX round 1 B2 on #4105).
        <span className="flex justify-end gap-1">
          {!r.platform_default && (
            <Tip content={t_i18n("Make default")} wrap="auto">
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                aria-label={t_i18n("Make default")}
                onClick={() => makeDefault(r)}
                disabled={setDefault.isPending}
              >
                <Icon name="star" size={16} aria-hidden />
              </Button>
            </Tip>
          )}
          {!r.builtin_key && !r.platform_default && (
            <Tip content={t_i18n("Delete")}>
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8 text-feedback-error-primary hover:text-feedback-error-primary"
                aria-label={t_i18n("Delete")}
                onClick={() => void remove(r)}
              >
                <Icon name="trash-2" size={16} aria-hidden />
              </Button>
            </Tip>
          )}
        </span>
      ),
    },
  ];

  return (
    <div className="space-y-6">
      <NavFamilyHeader
        to="/users-and-groups/roles"
        title="Roles"
        infoLabel={t_i18n("About roles")}
        info={t_i18n(
          "A role says what the members of its groups may create: agents, fleets, automations, integrations, knowledge bases, sharing, chat and API keys. A person gets every capability of their groups' roles, else the platform default role. Administrators hold every capability.",
        )}
        actions={
          <Button className="gap-1.5" onClick={() => openDialog(null)}>
            <Icon name="plus" size={16} aria-hidden /> {t_i18n("New role")}
          </Button>
        }
      />
      {ConfirmEl}

      <DataTable
        rows={roles}
        columns={columns}
        rowKey={(r) => r.id}
        onRowClick={(r) => openDialog(r)}
        defaultSort={DEFAULT_SORT}
        searchFields={(r) => [r.name, r.description, groupsText(r)]}
        searchPlaceholder={t_i18n("Search roles")}
        filters={[
          {
            key: "kind",
            label: "Kind",
            options: [
              { value: "builtin", label: t_i18n("Built-in") },
              { value: "custom", label: t_i18n("Custom") },
            ],
            values: (r) => [r.builtin_key ? "builtin" : "custom"],
          },
        ]}
        exportName="roles"
        urlKey={URL_KEY}
        storageKey={STORAGE_KEY}
        isLoading={isLoading}
        isError={isError}
        onRetry={() => void refetch()}
        emptyLabel={t_i18n("No roles yet")}
        rowTestId="roles-row"
      />

      {dialogOpen && <RoleDialog key={editing?.id ?? "new"} role={editing} open={dialogOpen} onOpenChange={setDialogOpen} />}
    </div>
  );
}
