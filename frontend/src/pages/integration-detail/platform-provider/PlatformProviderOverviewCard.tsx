import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import type { Integration, IntegrationFeedStatus } from "@/types";
import type { FeedCopy } from "./feed-copy";

/**
 * On the integration's Overview: whether the platform LLM provider runs on this
 * integration, and the way to the Models tab that creates or feeds it. The
 * console card reading `status` renders nothing while it loads, when it fails
 * or with AI off (the console tabs say why); this one renders nothing for a
 * non-admin while no provider is fed, since only an admin can make one.
 */
export function PlatformProviderOverviewCard({
  integration, status, copy,
}: {
  integration: Integration;
  status: IntegrationFeedStatus;
  copy: FeedCopy;
}) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const { llm_providers, can_link_provider, link_refusal } = status;
  const provider = llm_providers[0];
  if (!provider && !isAdmin) return null;
  const modelsPath = `/integrations/${integration.id}/models`;

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-base">
          <Icon name="server" size={16} className="text-accent" />
          {t_i18n("Platform LLM provider")}
        </CardTitle>
        <CardDescription>{t_i18n(copy.overviewDescription)}</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-wrap items-center justify-between gap-3 content-base">
        {provider ? (
          <>
            <div className="space-y-1">
              <p className="font-medium">{provider.display_name || t_i18n(copy.label)}</p>
              <p className="content-compact text-default-secondary">
                {t_i18n("{count, plural, one {# model offered} other {# models offered}}", { count: provider.available_models?.length ?? 0 })}
                {provider.default_model ? ` · ${t_i18n("Default: {model}", { model: provider.default_model })}` : ""}
              </p>
            </div>
            <Button asChild variant="secondary" size="sm" className="gap-1.5">
              <Link to={modelsPath}>
                <Icon name="boxes" size={16} />
                {t_i18n("Pick the models")}
              </Link>
            </Button>
          </>
        ) : can_link_provider ? (
          <>
            <p className="content-compact text-default-secondary">
              {t_i18n("The platform does not run on this integration yet. Offer the models you want in the Models tab, then create the provider from them.")}
            </p>
            <Button asChild size="sm" className="gap-1.5">
              <Link to={modelsPath}>
                <Icon name="boxes" size={16} />
                {t_i18n("Pick the models")}
              </Link>
            </Button>
          </>
        ) : (
          <>
            <p className="content-compact text-default-secondary">{link_refusal}</p>
            <Button asChild variant="secondary" size="sm" className="gap-1.5">
              <Link to={`/integrations/${integration.id}/config`}>
                <Icon name="settings" size={16} />
                {t_i18n("Open Configuration")}
              </Link>
            </Button>
          </>
        )}
      </CardContent>
    </Card>
  );
}
