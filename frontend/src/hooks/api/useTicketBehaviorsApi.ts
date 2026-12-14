// SPDX-License-Identifier: Apache-2.0

/**
 * The ticket behaviours of the CTEM cases (#5258, dev-docs/ctem-ticketing.md section 1bis):
 * `/api/v1/cases/ticket-behaviors`. One Default (seeded empty, never deleted) and one behaviour per team.
 * Every signed-in user reads; administrators add, edit and delete. Each write answers the whole list.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { TicketingSync } from "@/lib/organization-profile";

/** Where a GitHub behaviour files its issue: one fixed repository, or the repository the finding is on. */
export type RepositoryMode = "fixed" | "finding";

/** One behaviour as the API answers it. */
export interface TicketBehavior {
  id: string;
  /** `default` for the Default; the ticket correlation suffix of a team behaviour. */
  key: string;
  is_default: boolean;
  name: string;
  owner_group_id: string | null;
  owner_group_name: string | null;
  integration: string;
  project: string;
  repository_mode: RepositoryMode;
  repository: string;
  /** The ticket behaviour and eligibility. */
  sync: Partial<TicketingSync>;
  /** Whether this behaviour opens tickets (an integration is set). */
  configured: boolean;
  /** The default assignee's display name read through the integration (#5394); null: none set or not resolved. */
  assignee_name?: string | null;
  revision: number;
  updated_at: string | null;
}

/** The fields the dialog saves. */
export interface TicketBehaviorFields {
  name: string;
  owner_group_id: string | null;
  integration: string;
  project: string;
  repository_mode: RepositoryMode;
  repository: string;
  sync: TicketingSync;
}

const KEY = ["cases", "ticket-behaviors"] as const;
const PATH = "/cases/ticket-behaviors";

/** Every behaviour, the Default first, then the teams' by name. */
export function useTicketBehaviors() {
  return useQuery<{ behaviors: TicketBehavior[] }>({
    queryKey: KEY,
    queryFn: () => api.get(PATH),
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Add a team behaviour (POST), or replace one behaviour's fields (PUT, with the revision the dialog opened on). */
export function useSaveTicketBehavior() {
  const qc = useQueryClient();
  return useMutation<{ behaviors: TicketBehavior[] }, Error, { id: string | null; fields: TicketBehaviorFields; revision: number | null }>({
    mutationFn: ({ id, fields, revision }) => (id ? api.put(`${PATH}/${id}`, { ...fields, revision }) : api.post(PATH, fields)),
    onSuccess: (answer) => qc.setQueryData(KEY, answer),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Delete a team behaviour; the Default answers 409 `default_undeletable`. */
export function useDeleteTicketBehavior() {
  const qc = useQueryClient();
  return useMutation<{ behaviors: TicketBehavior[] }, Error, string>({
    mutationFn: (id) => api.delete(`${PATH}/${id}`),
    onSuccess: (answer) => qc.setQueryData(KEY, answer),
    meta: { suppressGlobalErrorToast: true },
  });
}
