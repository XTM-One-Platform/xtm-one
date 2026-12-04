/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/** Login history: one's own last sign-ins, and the number shown platform-wide. */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { LoginHistory, LoginHistorySettings } from "@/types";

const QUERY_KEY = ["login-history"] as const;
const SETTINGS_KEY = ["login-history", "settings"] as const;

export function useLoginHistory(enabled: boolean) {
  return useQuery<LoginHistory>({ queryKey: QUERY_KEY, queryFn: () => api.get("/login-history"), enabled });
}

export function useLoginHistorySettings(enabled: boolean) {
  return useQuery<LoginHistorySettings>({ queryKey: SETTINGS_KEY, queryFn: () => api.get("/login-history/settings"), enabled });
}

export function useUpdateLoginHistorySettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: LoginHistorySettings) => api.put<LoginHistorySettings>("/login-history/settings", body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: QUERY_KEY }),
  });
}
