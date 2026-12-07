import { useState } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import type { Integration, IntegrationFeedStatus } from "@/types";
import type { FeedCopy } from "./feed-copy";
import type { ProviderFeed } from "./useProviderFeed";

/**
 * On a console's Models tab: the platform LLM provider the integration feeds,
 * with the way to create it from the models offered below, to feed one made in
 * Settings, or to unlink it. An admin's card; anyone else reads why not.
 */
export function FeedProviderCard({
  integration, status, feed, copy,
}: {
  integration: Integration;
  status: IntegrationFeedStatus;
  feed: ProviderFeed;
  copy: FeedCopy;
}) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const [adoptId, setAdoptId] = useState<string>("");
  const { provider, canLink, busy } = feed;
  const adoptable = status.adoptable_providers;
  const selectionSize = feed.selected.size;
  const label = t_i18n(copy.label);
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-base">
          <Icon name="server" size={16} className="text-accent" />
          {t_i18n("Platform LLM provider")}
        </CardTitle>
        <CardDescription>{t_i18n(copy.description)}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 content-base">
        {provider ? (
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="space-y-1">
              <p className="font-medium">{provider.display_name || label}</p>
              <p className="content-compact text-default-secondary">
                {t_i18n("{count, plural, one {# model offered} other {# models offered}}", { count: provider.available_models?.length ?? 0 })}
                {provider.default_model ? ` · ${t_i18n("Default: {model}", { model: provider.default_model })}` : ""}
              </p>
              <p className="content-compact text-default-secondary">{t_i18n(copy.follows)}</p>
              {provider.models_env_locked && (
                <p className="content-compact text-feedback-warning-primary">{t_i18n("Its models are set by the environment and cannot be changed here.")}</p>
              )}
            </div>
            <div className="flex items-center gap-2">
              {isAdmin && (
                <Button asChild variant="secondary" size="sm">
                  <Link to="/settings/ai/models">{t_i18n("Open in Settings")}</Link>
                </Button>
              )}
              {canLink && (
                <Button variant="ghost" size="sm" className="gap-1.5" onClick={() => void feed.unlink()} disabled={busy}>
                  <Icon name="unlink" size={16} />
                  {t_i18n("Unlink")}
                </Button>
              )}
            </div>
          </div>
        ) : canLink ? (
          <div className="space-y-3">
            <p className="content-compact text-default-secondary">{t_i18n(copy.createHint)}</p>
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm" className="gap-1.5" onClick={feed.create} disabled={busy || selectionSize === 0}>
                <Icon name="bot" size={16} />
                {selectionSize === 0
                  ? t_i18n("Offer at least one model first")
                  : t_i18n("{count, plural, one {Create the provider with # model} other {Create the provider with # models}}", { count: selectionSize })}
              </Button>
              {adoptable.length > 0 && (
                <>
                  <span className="content-compact text-default-secondary">{t_i18n("or feed an existing one:")}</span>
                  <SearchableSelect
                    aria-label={t_i18n(copy.pickProvider)}
                    className="w-60"
                    options={adoptable.map((option) => ({ value: option.id, label: option.display_name || label }))}
                    value={adoptId}
                    onValueChange={setAdoptId}
                    placeholder={t_i18n(copy.pickProvider)}
                  />
                  <Button variant="secondary" size="sm" className="gap-1.5" disabled={!adoptId || busy} onClick={() => void feed.adopt(adoptId)}>
                    <Icon name="link-2" size={16} />
                    {t_i18n("Link")}
                  </Button>
                </>
              )}
            </div>
            {adoptable.length > 0 && <p className="content-compact text-default-secondary">{t_i18n(copy.adoptHint)}</p>}
          </div>
        ) : (
          <p className="content-compact text-default-secondary">
            {isAdmin
              ? status.link_refusal
              : t_i18n("Only an administrator can feed the platform LLM provider from {name}.", { name: integration.name })}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
