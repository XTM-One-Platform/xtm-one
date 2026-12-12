// SPDX-License-Identifier: Apache-2.0

/**
 * The Roles tab of a group (#5157): the roles the group carries, which give its
 * members their capabilities, CTEM rights included (CTEM Viewer, CTEM Operator).
 * Administrators only, as the group page. The server is the rule: `PUT /groups/{id}/roles`.
 * Drawn by AssignedItemsSection, the component the Managers tab uses too.
 */
import { useMemo } from "react";
import { Icon } from "@filigran/design-system";
import { AssignedItemsSection } from "@/components/groups/AssignedItemsSection";
import { Badge } from "@/components/ui/badge";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useGroupRoles, useSetGroupRoles } from "@/hooks/api/useGroupApi";
import { useRoles } from "@/hooks/api/useRoleApi";
import { useFormatter } from "@/i18n";
import { roleCapabilitiesText } from "@/lib/role-capabilities-text";
import type { GroupRole } from "@/types";

export function GroupRolesSection({ groupId }: { groupId: string }) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const [ConfirmEl, confirm] = useConfirm();
  const { data: carried = [], isLoading } = useGroupRoles(groupId);
  const { data: rolesList } = useRoles();
  const setRoles = useSetGroupRoles();

  const carriedIds = useMemo(() => new Set(carried.map((role) => role.id)), [carried]);
  const candidates = useMemo(
    () =>
      (rolesList?.roles ?? [])
        .filter((role) => !carriedIds.has(role.id))
        .map((role) => ({ value: role.id, label: role.name })),
    [rolesList, carriedIds],
  );

  const write = (roleIds: string[], done: string) =>
    setRoles.mutate(
      { groupId, roleIds },
      {
        onSuccess: () => toast({ title: t_i18n(done), variant: "success" }),
        onError: (err) => toast({ title: t_i18n("The roles could not be updated"), description: err.message, variant: "error" }),
      },
    );

  const handleRemove = async (role: GroupRole) => {
    const ok = await confirm({
      title: "Remove role",
      description: t_i18n('The members of this group lose the capabilities of "{name}" unless another of their groups carries it.', {
        name: role.name,
      }),
      confirmLabel: "Remove",
    });
    if (!ok) return;
    write(
      carried.filter((other) => other.id !== role.id).map((other) => other.id),
      "Role removed",
    );
  };

  return (
    <>
      {ConfirmEl}
      <AssignedItemsSection
        testId="group-roles"
        icon={({ size, className }) => <Icon name="shield-check" size={size} className={className} aria-hidden />}
        title="What the roles give"
        text="The members of this group get the capabilities of every role it carries, CTEM access included. Administrators keep every capability."
        addLabel="Add a role"
        addPlaceholder="Add a role..."
        addEmpty="No role to add"
        options={candidates}
        onAdd={(roleId) => write([...carried.map((role) => role.id), roleId], "Role added")}
        pending={setRoles.isPending}
        isLoading={isLoading}
        emptyText="No role yet. Its members get the platform default role unless another of their groups carries one."
        items={carried.map((role) => ({
          id: role.id,
          removeLabel: t_i18n("Remove role"),
          onRemove: () => void handleRemove(role),
          content: (
            <div className="min-w-0 flex-1 space-y-0.5">
              <span className="flex min-w-0 items-center gap-2">
                <TruncatedText text={role.name} className="min-w-0 content-base font-medium" />
                {role.builtin_key && (
                  <Badge variant="outline" className="shrink-0 whitespace-nowrap">
                    {t_i18n("Built-in (role)")}
                  </Badge>
                )}
              </span>
              {/* ja and other CJK labels wrap between words, never inside one (エー / ジェント). */}
              <p lang={intl.locale} className="content-compact text-default-secondary break-words [word-break:keep-all]">
                {roleCapabilitiesText(role, t_i18n, intl.locale)}
              </p>
            </div>
          ),
        }))}
      />
    </>
  );
}
