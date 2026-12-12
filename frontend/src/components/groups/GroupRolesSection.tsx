// SPDX-License-Identifier: Apache-2.0

/**
 * The Roles tab of a group (#5157): the roles the group carries, which give its
 * members their capabilities, CTEM rights included (CTEM Viewer, CTEM Operator).
 * Administrators only, as the group page. The server is the rule: `PUT /groups/{id}/roles`.
 */
import { useMemo } from "react";
import { Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useGroupRoles, useSetGroupRoles } from "@/hooks/api/useGroupApi";
import { useRoles } from "@/hooks/api/useRoleApi";
import { useFormatter } from "@/i18n";
import { CAPABILITIES, CAPABILITY_LABELS } from "@/lib/capabilities";
import type { GroupRole } from "@/types";

/** The capabilities a role carries, in the server's order, as one line. */
function roleCapabilitiesText(role: Pick<GroupRole, "capabilities">, t: (key: string) => string): string {
  const held = CAPABILITIES.filter((c) => role.capabilities.includes(c));
  if (held.length === 0) return t("None");
  if (held.length === CAPABILITIES.length) return t("Every capability");
  return held.map((c) => t(CAPABILITY_LABELS[c])).join(", ");
}

export function GroupRolesSection({ groupId }: { groupId: string }) {
  const { t_i18n } = useFormatter();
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

  const handleAdd = (roleId: string) => {
    if (!roleId) return;
    write([...carried.map((role) => role.id), roleId], "Role added");
  };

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
    <div className="space-y-4" data-testid="group-roles">
      {ConfirmEl}
      <Card>
        <CardContent className="flex flex-wrap items-start gap-4 p-4">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-sm bg-accent/10">
            <Icon name="shield-check" size={16} className="text-accent" aria-hidden />
          </div>
          <div className="min-w-0 flex-1 space-y-1">
            <p className="content-base font-medium">{t_i18n("What the roles give")}</p>
            <p className="content-compact text-default-secondary">
              {t_i18n(
                "The members of this group get the capabilities of every role it carries, CTEM access included. Administrators keep every capability.",
              )}
            </p>
          </div>
          <SearchableSelect
            aria-label={t_i18n("Add a role")}
            className="w-72"
            options={candidates}
            value=""
            onValueChange={handleAdd}
            placeholder={t_i18n("Add a role...")}
            emptyMessage={t_i18n("No role to add")}
            disabled={setRoles.isPending}
          />
        </CardContent>
      </Card>

      {isLoading ? (
        <div className="flex items-center justify-center py-12">
          <div className="h-6 w-6 animate-spin rounded-full border-2 border-accent border-t-transparent" />
        </div>
      ) : carried.length === 0 ? (
        <div className="rounded-sm border border-dashed border-elevation-subtle-soft layer-1 bg-elevation-default p-8 text-center">
          <Icon name="shield-check" size={24} className="mx-auto mb-2 text-default-disabled" aria-hidden />
          <p className="content-base text-default-secondary">
            {t_i18n("No role yet. Its members get the platform default role unless another of their groups carries one.")}
          </p>
        </div>
      ) : (
        <ul className="space-y-2">
          {carried.map((role) => (
            <li
              key={role.id}
              className="flex items-center gap-3 rounded-sm border border-elevation-subtle-soft layer-1 bg-elevation-default px-4 py-2.5"
            >
              <div className="min-w-0 flex-1 space-y-0.5">
                <span className="flex min-w-0 items-center gap-2">
                  <TruncatedText text={role.name} className="min-w-0 content-base font-medium" />
                  {role.builtin_key && (
                    <Badge variant="outline" className="shrink-0 whitespace-nowrap">
                      {t_i18n("Built-in")}
                    </Badge>
                  )}
                </span>
                <p className="content-compact text-default-secondary">{roleCapabilitiesText(role, t_i18n)}</p>
              </div>
              <Tip content={t_i18n("Remove role")}>
                <button
                  type="button"
                  aria-label={t_i18n("Remove role")}
                  className="text-default-secondary transition-colors hover:text-feedback-error-primary"
                  disabled={setRoles.isPending}
                  onClick={() => handleRemove(role)}
                >
                  <Icon name="x" size={16} aria-hidden />
                </button>
              </Tip>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
