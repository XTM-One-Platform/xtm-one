// SPDX-License-Identifier: Apache-2.0

/**
 * The owners of the inventory (#5150, #5152; dev-docs/asset-model.md section 4): an owner is a platform account or a
 * team (a group), never free text. An asset takes its own owner, else the owner of its smallest owned asset group,
 * else the instance default; every inventory reader reads it with its name, only an administrator sets it.
 */

import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";

/** Where an asset's owner comes from. */
type OwnerOrigin = "asset" | "asset_group" | "default";

/** An owner as the API names it: a person (name, email) or a team (name, member count). */
export interface OwnerLabel {
  kind: "user" | "group";
  id: string;
  /** Absent when the account or team no longer exists. */
  name?: string;
  email?: string;
  members?: number;
}

/** The effective owner of one asset, its origin, the group it is inherited from and the other owners. */
export interface EffectiveOwner {
  owner: OwnerLabel | null;
  origin: OwnerOrigin | null;
  via_group: { id: string; name: string } | null;
  contributors: OwnerLabel[];
  /** Owner set on the asset only: what the asset resolves to once that owner is removed (`null`: nobody). */
  fallback?: EffectiveOwner | null;
}

/** A suggested owner text no account or team matched, and the asset or group it was suggested for (which exists). */
export interface UnresolvedOwner {
  subject_kind: "asset" | "asset_group";
  subject_key: string;
  /** The asset's or the group's id. */
  subject_id: string;
  subject_name: string;
  text: string;
  suggested_by: string;
}

/** One server page of the suggested owners (#5393): `total` counts every match, `facets` the matches per source and kind. */
export interface UnresolvedOwnersPage {
  items: UnresolvedOwner[];
  total: number;
  facets: { source: Record<string, number>; kind: Record<string, number> };
  /** Every dismissed suggestion, whatever the search: the "Show dismissed" count. */
  dismissed_total?: number;
}

/** What the suggested owners table asks the server for. */
export interface UnresolvedOwnersQuery {
  offset: number;
  limit: number;
  q?: string;
  sort?: "text" | "subject" | "source" | "kind";
  direction?: "asc" | "desc";
  sources?: readonly string[];
  kinds?: readonly string[];
  /** The dismissed suggestions instead of the open ones. */
  dismissed?: boolean;
}

/**
 * A bulk action on the suggested owners (#5393): `subjects` names the selected rows; omitted, every match of the
 * search and filters. `set_owner` takes the user or team picked.
 */
export interface UnresolvedBulkRequest {
  action: "set_owner" | "dismiss" | "restore";
  subjects?: { subject_kind: UnresolvedOwner["subject_kind"]; subject_key: string }[];
  q?: string;
  source?: readonly string[];
  kind?: readonly string[];
  user_id?: string;
  group_id?: string;
  reason?: string;
}

/** The owner a person sets: a user or a team, or neither to clear it. */
export type OwnerChoice = { user_id: string } | { group_id: string } | null;

const OWNERS_KEY = ["organization-assets", "owners"] as const;

/** The effective owners of the assets of one list page, keyed by asset id (one call per page, at most 500 ids). */
export function useEffectiveOwners(assetIds: readonly string[]) {
  const ids = [...assetIds].sort();
  return useQuery<{ items: Record<string, EffectiveOwner> }>({
    queryKey: [...OWNERS_KEY, "effective", ids],
    queryFn: () => api.post("/inventory/assets/owners/effective", { asset_ids: ids.slice(0, 500) }),
    enabled: ids.length > 0,
    // An optional read beside the table: a failure leaves the page and the cell says the owner is unknown.
    throwOnError: false,
    retry: 1,
  });
}

/**
 * One page of the suggested owners no account or team matched, for an administrator to map (#5393): searched,
 * filtered, sorted and paged on the server; only suggestions whose asset or group still exists.
 */
export function useUnresolvedOwners(enabled: boolean, query: UnresolvedOwnersQuery) {
  const qs = new URLSearchParams({ offset: String(query.offset), limit: String(query.limit) });
  if (query.q?.trim()) qs.set("q", query.q.trim());
  if (query.sort) qs.set("sort", query.sort);
  if (query.direction) qs.set("direction", query.direction);
  for (const source of query.sources ?? []) qs.append("source", source);
  for (const kind of query.kinds ?? []) qs.append("kind", kind);
  if (query.dismissed) qs.set("dismissed", "true");
  const path = `/inventory/assets/owners/unresolved?${qs.toString()}`;
  return useQuery<UnresolvedOwnersPage>({
    queryKey: [...OWNERS_KEY, "unresolved", path],
    queryFn: () => api.get(path),
    enabled,
    // The previous page stays shown while a filter or page change refetches, so the toolbar never remounts.
    placeholderData: keepPreviousData,
    throwOnError: false,
    retry: 1,
  });
}

/** The owner set on one asset group (`null`: none set). */
export function useAssetGroupOwner(groupId: string | undefined) {
  return useQuery<{ owner: (OwnerLabel & { origin?: string }) | null }>({
    queryKey: [...OWNERS_KEY, "group", groupId],
    queryFn: () => api.get(`/inventory/asset-groups/${groupId}/owner`),
    enabled: Boolean(groupId),
    throwOnError: false,
    retry: 1,
  });
}

/** The most group ids one owners request takes (the route refuses more). */
const GROUP_OWNERS_BATCH = 500;

type GroupOwners = Record<string, (OwnerLabel & { origin?: string }) | null>;

/**
 * The owners set on the listed asset groups, keyed by group id (`null`: none set). The groups list is not paginated,
 * so the ids are sent in requests of at most 500 and every group is answered, past the 500th included.
 */
export function useAssetGroupOwners(groupIds: readonly string[]) {
  const ids = [...groupIds].sort();
  return useQuery<{ items: GroupOwners }>({
    queryKey: [...OWNERS_KEY, "groups", ids],
    queryFn: async () => {
      const batches: string[][] = [];
      for (let start = 0; start < ids.length; start += GROUP_OWNERS_BATCH) batches.push(ids.slice(start, start + GROUP_OWNERS_BATCH));
      const pages = await Promise.all(
        batches.map((group_ids) => api.post<{ items: GroupOwners }>("/inventory/asset-groups/owners", { group_ids })),
      );
      return { items: Object.assign({}, ...pages.map((page) => page.items)) as GroupOwners };
    },
    enabled: ids.length > 0,
    // An optional read beside the table: a failure leaves the page and the cell says the owner is unknown.
    throwOnError: false,
    retry: 1,
  });
}

/** Set one owner on, dismiss or restore several suggested owners (#5393); administrators only. */
export function useBulkUnresolvedOwners() {
  const qc = useQueryClient();
  return useMutation<{ written: number }, Error, UnresolvedBulkRequest>({
    mutationFn: (body) => api.post("/inventory/assets/owners/unresolved/bulk", body),
    // The card says what was written, or why not, in its own toast.
    meta: { suppressGlobalErrorToast: true },
    onSettled: () => void qc.invalidateQueries({ queryKey: OWNERS_KEY }),
  });
}

/** Set or clear the owner of an asset (by id) or an asset group (by id); administrators only. */
export function useSetOwner() {
  const qc = useQueryClient();
  return useMutation<{ owner: { kind: string; id: string } | null }, Error, { subject: "asset" | "asset_group"; id: string; owner: OwnerChoice }>({
    mutationFn: ({ subject, id, owner }) =>
      subject === "asset"
        ? api.put(`/inventory/assets/${id}/owner`, owner ?? {})
        : api.put(`/inventory/owners/asset_group/${id}`, owner ?? {}),
    // The inventory dialog and OwnerPicker say a refused owner in their own words: no second, generic toast.
    meta: { suppressGlobalErrorToast: true },
    onSettled: () => void qc.invalidateQueries({ queryKey: OWNERS_KEY }),
  });
}
