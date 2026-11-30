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

import { useNavigate } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { useCreateDashboardFromIntegration } from "@/hooks/api/useCustomDashboardApi";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useFormatter } from "@/i18n";
import type { Integration, ProviderCatalogItem } from "@/types";

/**
 * The dashboard an integration's provider ships (`dashboard_integration_packs`), offered on the
 * integration's Overview: one click creates it for the viewer, reading through this integration
 * with their own access, and opens it in the Dashboard Studio. Nothing while the studio is off or
 * the provider ships none.
 */
export function IntegrationDashboardCard({ integration, catalogEntry }: { integration: Integration; catalogEntry?: ProviderCatalogItem }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const studio = useFeatureFlag("DASHBOARD_STUDIO");
  const create = useCreateDashboardFromIntegration();
  const shipped = catalogEntry?.shipped_dashboard;
  if (!studio || !shipped) return null;

  const open = () =>
    create.mutate(integration.id, {
      onSuccess: (dashboard) => navigate(`/dashboards/${dashboard.id}/studio`),
      onError: (error: Error) =>
        toast({ title: t_i18n("The dashboard could not be created"), description: error.message, variant: "error" }),
    });

  return (
    <Card data-testid="integration-dashboard-card">
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 space-y-1.5">
            <CardTitle className="flex items-center gap-2 text-base">
              <Icon name="layout-dashboard" size={16} className="text-accent" />
              {shipped.title ?? t_i18n("Dashboard")}
            </CardTitle>
            {shipped.description && <CardDescription>{shipped.description}</CardDescription>}
          </div>
          <Button size="sm" onClick={open} disabled={create.isPending}>
            {t_i18n("Create in the Dashboard Studio")}
          </Button>
        </div>
      </CardHeader>
      <CardContent className="content-compact text-default-secondary">
        {t_i18n(
          "This integration ships a ready-made dashboard of {count} panels. It is created as your own dashboard, reads this integration with each viewer's own access, and can be edited, shared and published like any other.",
          { count: shipped.visualization_count },
        )}
      </CardContent>
    </Card>
  );
}
