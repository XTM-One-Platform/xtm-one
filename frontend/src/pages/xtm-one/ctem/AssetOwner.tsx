// SPDX-License-Identifier: Apache-2.0

/**
 * The owner of an asset or an asset group in CTEM > Inventory (#5152): a platform account or a team, read by every
 * inventory reader with its name and where it comes from, set by an administrator through a picker of teams and
 * people (never free text). The device user an endpoint manager reports stays its own field (AssetOverview).
 */
import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useUserDirectory } from "@/hooks/api/useAuthApi";
import { useSetOwner, type EffectiveOwner, type OwnerChoice, type OwnerLabel } from "@/hooks/api/useAssetOwnersApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useCanonicalAssets } from "@/hooks/api/useInventoryApi";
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

/**
 * What removing an owner leaves, as the picker's pinned choice (UX r1 B2 on #5179): the inherited group owner, else
 * the default case owner, by name; "No owner" only when nothing remains.
 */
export function fallbackLabel(fallback: EffectiveOwner | null | undefined, t: Translate): string {
  if (!fallback?.owner) return t("No owner");
  const owner = ownerName(fallback.owner, t);
  if (fallback.origin === "asset_group") return t("Use the inherited owner ({owner}, from {group})", { owner, group: fallback.via_group?.name ?? "" });
  return t("Use the default case owner ({owner})", { owner });
}

/**
 * What the picker of one asset opens on, from its effective owner (UX r2 B1 on #5179): the owner set on the asset as
 * `current` with what removing it leaves as `fallback`; an inherited or default owner as `fallback` alone. The asset
 * page and the Suggested owners rows read it here, so both say the same.
 */
export function assetPickerOwners(effective: EffectiveOwner | null | undefined): { current: OwnerLabel | null; fallback: EffectiveOwner | null } {
  if (effective?.origin === "asset") return { current: effective.owner ?? null, fallback: effective.fallback ?? null };
  return { current: null, fallback: effective?.owner ? effective : null };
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
    // The design system tooltip names a cut name and its origin (UX r1 B1 on #5179), never a native title.
    // 9rem keeps the inventory table inside its 1212 px box at 1728 in es, the widest catalog (12rem: 1259 px).
    <span className="block min-w-0 max-w-[9rem]">
      <TruncatedText text={name} tip={origin || undefined} />
      {origin && <TruncatedText text={origin} className="content-caption text-default-secondary" />}
    </span>
  );
}

/**
 * The team-then-person select of an owner (#5152, #5205): the teams, then the people the search finds, the current
 * owner and the last pick kept by name when the search no longer lists them, and the caller's pinned choices above.
 * Controlled: the asset page saves a pick at once, the inventory dialog keeps it until Save.
 */
export function OwnerSelect({
  id,
  labelledBy,
  current,
  value,
  onValueChange,
  pinned,
  disabled,
  placeholder,
  className = "w-full min-w-[14rem]",
}: {
  id?: string;
  labelledBy: string;
  /** The owner set on the subject itself, kept by name in the list. */
  current: OwnerLabel | null;
  value: string;
  onValueChange: (value: string) => void;
  pinned: readonly SelectOption[];
  disabled?: boolean;
  /** What the empty field reads, the search prompt by default. */
  placeholder?: string;
  className?: string;
}) {
  const { t_i18n } = useFormatter();
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState<SelectOption | null>(null);
  const { data: groups } = useGroups();
  const { data: people } = useUserDirectory(query);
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
  const listed = [...teamOptions, ...peopleOptions];
  const currentValue = ownerValue(current);
  const kept: SelectOption[] = [
    ...(current ? [{ value: currentValue, label: ownerName(current, t_i18n), description: ownerDetail(current, t_i18n) }] : []),
    ...(picked && picked.value === value && picked.value !== currentValue ? [{ value: picked.value, label: picked.label, description: picked.description }] : []),
  ].filter((o) => !listed.some((l) => l.value === o.value));
  const onPick = (next: string) => {
    setPicked([...kept, ...listed].find((o) => o.value === next) ?? null);
    onValueChange(next);
  };
  return (
    <SearchableSelect
      id={id}
      aria-labelledby={labelledBy}
      className={className}
      options={[...kept, ...listed]}
      pinned={pinned}
      onSearchChange={setQuery}
      placeholder={placeholder ?? t_i18n("Search a team or a person")}
      value={value}
      onValueChange={onPick}
      disabled={disabled}
    />
  );
}

/**
 * The owner picker of an administrator: teams then people, the current owner kept by name, and pinned the choice
 * that removes the owner set here, named by what the subject then resolves to (`fallback`: the inherited group
 * owner or the default case owner; "No owner" only when nothing remains). Saves at once through PUT, then the owner
 * reads are asked again.
 */
export function OwnerPicker({
  subject,
  id,
  current,
  fallback = null,
  labelledBy,
  onDone,
}: {
  subject: "asset" | "asset_group";
  id: string;
  /** The owner set on the subject itself; `null` when none is set (inherited, default or nobody). */
  current: OwnerLabel | null;
  /** What the subject resolves to without an owner of its own. */
  fallback?: EffectiveOwner | null;
  labelledBy: string;
  onDone: () => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const save = useSetOwner();
  const value = ownerValue(current);
  const onPick = (next: string) => {
    if (next === value) {
      onDone();
      return;
    }
    save.mutate(
      { subject, id, owner: ownerChoice(next) },
      {
        onSuccess: () => {
          const removed = fallback?.owner ? t_i18n("Owner set on the asset removed") : t_i18n("Owner removed");
          toast({ title: next === NO_OWNER ? removed : t_i18n("Owner saved"), variant: "success" });
          onDone();
        },
        onError: (error) => toast({ title: t_i18n("The CTEM owner was not saved"), description: error.message, variant: "error" }),
      },
    );
  };
  return (
    <div className="flex items-center gap-2">
      <OwnerSelect
        labelledBy={labelledBy}
        current={current}
        pinned={[{ value: NO_OWNER, label: fallbackLabel(fallback, t_i18n) }]}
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

/**
 * The asset owner field of the update form (#5583 UX r2 B2): the accountable person or group, informational, never a
 * CTEM owner. It suggests the inventory identities (the directory's users and groups) whose name holds what is typed,
 * and takes any other name as free text; the asset page links a name that matches an identity.
 */
export function AssetOwnerInput({ value, onChange, placeholder }: { value: string; onChange: (value: string) => void; placeholder?: string }) {
  const listId = useId();
  const identities = useCanonicalAssets({ q: value, offset: 0, limit: 20, filters: { category: ["identity"] } });
  const names = [...new Set((identities.data?.items ?? []).map((item) => item.name).filter(Boolean))];
  return (
    <>
      <Input
        id="entry-asset_owner"
        aria-labelledby={settingsFieldLabelId("entry-asset_owner")}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        maxLength={200}
        list={listId}
        autoComplete="off"
        data-testid="ctem-entry-asset-owner"
      />
      <datalist id={listId}>
        {names.map((name) => (
          <option key={name} value={name} />
        ))}
      </datalist>
    </>
  );
}
