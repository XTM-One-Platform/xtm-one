// SPDX-License-Identifier: Apache-2.0

/** Department-grade LLM analytics: the department mapping and its preview. */

import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type {
  CostCarrierView,
  DepartmentMapping,
  DepartmentMappingResponse,
  DepartmentPeoplePage,
  DepartmentPreview,
  DirectoryImportResult,
} from "@/types";

const MAPPING_KEY = ["insights", "departments"] as const;
const PREVIEW_KEY = ["insights", "departments", "preview"] as const;
const PEOPLE_KEY = ["insights", "departments", "people"] as const;
const CARRIER_KEY = ["insights", "carriers"] as const;

export function useDepartmentMapping() {
  return useQuery<DepartmentMappingResponse>({
    queryKey: MAPPING_KEY,
    queryFn: () => api.get("/insights/departments"),
  });
}

/**
 * The departments an administrator picks as an agent's or a fleet's cost
 * department (#6349): a side read of a settings form, so a failure never
 * replaces the page (the field says it inline) and it is read only when shown.
 */
export function useCostDepartmentOptions(enabled: boolean) {
  return useQuery<DepartmentMappingResponse, Error, { id: string; name: string }[]>({
    queryKey: MAPPING_KEY,
    queryFn: () => api.get("/insights/departments"),
    enabled,
    throwOnError: false,
    retry: false,
    select: (mapping) =>
      mapping.departments.flatMap((department) => (department.id ? [{ id: department.id, name: department.name }] : [])),
  });
}

export function useDepartmentPreview(enabled: boolean) {
  return useQuery<DepartmentPreview>({
    queryKey: PREVIEW_KEY,
    queryFn: () => api.get("/insights/departments/preview"),
    enabled,
  });
}

/** One page of the active people, the department each resolves to and what decided it. */
export function useDepartmentPeople(params: {
  search: string;
  departments: string[];
  sources: string[];
  sort: string;
  direction: "asc" | "desc";
  limit: number;
  offset: number;
}) {
  const query = new URLSearchParams({
    search: params.search,
    sort: params.sort,
    direction: params.direction,
    limit: String(params.limit),
    offset: String(params.offset),
  });
  for (const department of params.departments) query.append("department", department);
  for (const source of params.sources) query.append("source", source);
  return useQuery<DepartmentPeoplePage>({
    queryKey: [...PEOPLE_KEY, query.toString()],
    queryFn: () => api.get(`/insights/departments/people?${query.toString()}`),
    placeholderData: keepPreviousData,
    // A side list of the settings page: its failure stays in the table.
    throwOnError: false,
  });
}

export function useSetMainDepartment() {
  const qc = useQueryClient();
  return useMutation<{ people: unknown[] }, Error, { people: string[]; department: string | null }>({
    mutationFn: (body) => api.put("/insights/departments/people", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: PREVIEW_KEY }).then(() => qc.invalidateQueries({ queryKey: PEOPLE_KEY })),
    // The dialog says a refusal itself.
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Who carries the cost of an agent or a fleet, and its quota when moved: a side read of its settings, never the page's error. */
export function useCostCarrier(kind: "agent" | "fleet", id: string, enabled = true) {
  return useQuery<{ carriers: CostCarrierView[] }, Error, CostCarrierView | null>({
    queryKey: [...CARRIER_KEY, kind, id],
    queryFn: () => api.get(`/insights/carriers?${new URLSearchParams({ kind, id }).toString()}`),
    enabled,
    throwOnError: false,
    retry: false,
    select: (answer) => answer.carriers[0] ?? null,
  });
}

export function useSetCostCarrier() {
  const qc = useQueryClient();
  return useMutation<CostCarrierView, Error, { kind: "agent" | "fleet"; id: string; person: string | null; since: string | null; quota: boolean }>({
    mutationFn: (body) => api.put("/insights/carriers", body),
    // A fleet's carrier is also what its agents read.
    onSuccess: () => qc.invalidateQueries({ queryKey: CARRIER_KEY }),
    // The field and its dialog say a refusal themselves.
    meta: { suppressGlobalErrorToast: true },
  });
}

export function useSaveDepartmentMapping() {
  const qc = useQueryClient();
  return useMutation<DepartmentMappingResponse, Error, DepartmentMapping>({
    mutationFn: (mapping) => api.put("/insights/departments", mapping),
    onSuccess: (saved) => {
      qc.setQueryData(MAPPING_KEY, saved);
      qc.invalidateQueries({ queryKey: PREVIEW_KEY });
      qc.invalidateQueries({ queryKey: PEOPLE_KEY });
    },
  });
}

export function useImportDirectoryDepartments() {
  const qc = useQueryClient();
  return useMutation<DirectoryImportResult, Error, { email: string; department: string | null }[]>({
    mutationFn: (entries) => api.post("/insights/departments/directory", { entries }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: PREVIEW_KEY });
      qc.invalidateQueries({ queryKey: PEOPLE_KEY });
    },
  });
}

export function useApplyDepartmentsToHistory() {
  const qc = useQueryClient();
  return useMutation<DepartmentMappingResponse["backfill"], Error, void>({
    mutationFn: () => api.post("/insights/departments/history", { rewrite: true }),
    onSuccess: () => qc.invalidateQueries({ queryKey: MAPPING_KEY }),
  });
}
