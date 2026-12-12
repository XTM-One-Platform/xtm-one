// SPDX-License-Identifier: Apache-2.0

/**
 * The owner of an asset or an asset group in CTEM > Inventory (#5152): a platform account or a team, read by every
 * inventory reader with its name and where it comes from, set by an administrator through a picker of teams and
 * people (never free text). The device user an endpoint manager reports stays its own field (AssetOverview).
 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { useToast } from "@/components/ui/toast";
import { useUserDirectory } from "@/hooks/api/useAuthApi";
import { useSetOwner, type EffectiveOwner, type OwnerChoice, type OwnerLabel } from "@/hooks/api/useAssetOwnersApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useFormatter } from "@/i18n";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

/** The value of the "no owner" choice of the picker. */
export const NO_OWNER = "";

/** The name an owner is shown by; an account or team that no longer exists is said so, never a bare id. */
export function ownerName(owner: OwnerLabel | null | undefined, t: Translate): string {
  if (!owner) return "";
  if (owner.name) return owner.name;
  return owner.kind === "group" ? t("Deleted team") : t("Deleted account");
}

/** The second line of an owner: a person's email, a team's member count. */
export function ownerDetail(owner: OwnerLabel | null | undefined, t: Translate): string {
  if (!owner?.name) return "";
  if (owner.kind === "group") return t("Team, {count, plural, =0 {no member} one {# member} other {# members}}", { count: owner.members ?? 0 });
  return owner.email ?? "";
}

/** Where an effective owner comes from, in one line. */
export function ownerOrigin(effective: EffectiveOwner | null | undefined, t: Translate): string {
  if (!effective?.owner) return "";
  if (effective.origin === "asset") return t("Set on the asset");
  if (effective.origin === "asset_group") return t("Inherited from {group}", { group: effective.via_group?.name ?? "" });
  return t("Default case owner");
}

/** The picker value of an owner: `user:<id>` or `group:<id>`. */
export function ownerValue(owner: Pick<OwnerLabel, "kind" | "id"> | null | undefined): string {
  return owner ? `${owner.kind}:${owner.id}` : NO_OWNER;
}

/** The write a picker value makes. */
export function ownerChoice(value: string): OwnerChoice {
  const [kind, id] = value.split(":", 2);
  if (!id) return null;
  return kind === "group" ? { group_id: id } : { user_id: id };
}

/** The owner cell of an inventory table: the name, the origin under it; empty when nobody owns the asset. */
export function OwnerCell({ effective, failed }: { effective: EffectiveOwner | undefined; failed?: boolean }) {
  const { t_i18n } = useFormatter();
  if (failed) return <span className="text-default-secondary">{t_i18n("Owner unknown")}</span>;
  if (!effective?.owner) return null;
  const name = ownerName(effective.owner, t_i18n);
  const origin = ownerOrigin(effective, t_i18n);
  return (
    <span className="block min-w-0 max-w-[12rem]" title={origin ? `${name}\n${origin}` : name}>
      <span className="block truncate">{name}</span>
      {origin && <span className="block truncate content-caption text-default-secondary">{origin}</span>}
    </span>
  );
}

/**
 * The owner picker of an administrator: teams then people, the current owner kept by name, "No owner" pinned.
 * Saves at once through PUT, then the owner reads are asked again.
 */
export function OwnerPicker({
  subject,
  id,
  current,
  labelledBy,
  onDone,
}: {
  subject: "asset" | "asset_group";
  id: string;
  current: OwnerLabel | null;
  labelledBy: string;
  onDone: () => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const [query, setQuery] = useState("");
  const { data: groups } = useGroups();
  const { data: people } = useUserDirectory(query);
  const save = useSetOwner();
  const term = query.trim().toLowerCase();
  const teamOptions: SelectOption[] = (groups ?? [])
    .filter((g) => !term || g.name.toLowerCase().includes(term))
    .map((g) => ({
      value: `group:${g.id}`,
      label: g.name,
      group: t_i18n("Teams"),
      description: t_i18n("{count, plural, =0 {no member} one {# member} other {# members}}", { count: g.member_count }),
    }));
  const peopleOptions: SelectOption[] = (people ?? []).map((p) => ({ value: `user:${p.id}`, label: p.full_name || p.email, description: p.email, group: t_i18n("People") }));
  const value = ownerValue(current);
  const kept: SelectOption[] =
    current && ![...teamOptions, ...peopleOptions].some((o) => o.value === value) ? [{ value, label: ownerName(current, t_i18n), description: ownerDetail(current, t_i18n) }] : [];
  const onPick = (next: string) => {
    if (next === value) {
      onDone();
      return;
    }
    save.mutate(
      { subject, id, owner: ownerChoice(next) },
      {
        onSuccess: () => {
          toast({ title: next === NO_OWNER ? t_i18n("Owner removed") : t_i18n("Owner saved"), variant: "success" });
          onDone();
        },
        onError: (error) => toast({ title: t_i18n("The owner was not saved"), description: error.message, variant: "error" }),
      },
    );
  };
  return (
    <div className="flex items-center gap-2">
      <SearchableSelect
        aria-labelledby={labelledBy}
        className="w-full min-w-[14rem]"
        options={[...kept, ...teamOptions, ...peopleOptions]}
        pinned={[{ value: NO_OWNER, label: t_i18n("No owner") }]}
        onSearchChange={setQuery}
        placeholder={t_i18n("Search a team or a person")}
        value={value}
        onValueChange={onPick}
        disabled={save.isPending}
      />
      <Button variant="ghost" size="sm" onClick={onDone} disabled={save.isPending}>
        {t_i18n("Cancel")}
      </Button>
    </div>
  );
}
