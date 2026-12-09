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

/** SSO configuration hooks (Settings > Access and security > Authentication). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { SSOConfig, SSOLicenseNotice, SSOOIDCTestResult, UpdateSSOConfigRequest } from "@/types";

export function useSSOConfig() {
  return useQuery<SSOConfig>({
    queryKey: ["sso-config"],
    queryFn: () => api.get("/settings/sso"),
  });
}

/** The banner administrators see while the license that keeps SSO and SCIM on ends soon; `null` otherwise. */
export function useSsoLicenseNotice(enabled: boolean) {
  return useQuery<SSOLicenseNotice | null>({
    queryKey: ["sso-license-notice"],
    queryFn: () => api.get("/settings/sso/license-notice"),
    enabled,
    staleTime: 60 * 60 * 1000,
  });
}

export function useUpdateSSOConfig() {
  const qc = useQueryClient();
  return useMutation<SSOConfig, Error, UpdateSSOConfigRequest>({
    mutationFn: (body) => api.put("/settings/sso", body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["sso-config"] });
      qc.invalidateQueries({ queryKey: ["auth-config"] });
    },
  });
}

// Tries the URL typed in the form, saved or not.
export function useTestOidcDiscovery() {
  return useMutation<SSOOIDCTestResult, Error, string>({
    mutationFn: (oidc_discovery_url) =>
      api.post("/settings/sso/test-oidc", { oidc_discovery_url }),
  });
}
