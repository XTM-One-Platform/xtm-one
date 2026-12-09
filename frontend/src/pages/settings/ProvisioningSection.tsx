// SPDX-License-Identifier: Apache-2.0

/**
 * Settings > Access and security > Provisioning (#122).
 *
 * The SCIM cards (Enterprise Edition, `ScimCards.tsx`) and, between them, the
 * review list of every deactivation: what the cascade moved, disabled or kept,
 * each item marked done by an administrator. Contract: dev-docs/scim.md,
 * dev-docs/user-deactivation.md.
 */
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  useDeactivations,
  useResolveReviewItem,
  type DeactivationEpisode,
  type ReviewResolution,
} from "@/hooks/api/useProvisioningApi";
import { useFormatter } from "@/i18n";
import {
  DEACTIVATION_SOURCE_LABELS,
  labelOf as label,
  REVIEW_ACTION_LABELS,
  REVIEW_DETAIL_LABELS,
} from "@/lib/provisioning-labels";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { Icon, Spinner } from "@filigran/design-system";
import { ActivityCard, ScimCard } from "./ScimCards";

function EpisodeRow({ episode }: { episode: DeactivationEpisode }) {
  const { t_i18n, intl } = useFormatter();
  const resolve = useResolveReviewItem();
  const open = episode.review_items.filter((item) => !item.reviewed_at);
  const mark = (key: string, resolution: ReviewResolution) =>
    resolve.mutate({ episodeId: episode.id, key, resolution });
  return (
    <div className="space-y-2 rounded-sm border border-elevation-subtle p-3" data-testid="deactivation-episode">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="min-w-0 truncate content-base font-medium" title={episode.user_email ?? ""}>
          {episode.user_name || episode.user_email}
        </p>
        <div className="flex items-center gap-2">
          {episode.deprovisioned && <Badge variant="outline" className="content-caption">{t_i18n("Removed by the identity provider")}</Badge>}
          <span className="content-compact text-default-secondary">
            {t_i18n(label(DEACTIVATION_SOURCE_LABELS, episode.source, "Platform"))}
            {episode.deactivated_at ? `, ${formatShortDateTimeIntl(intl, episode.deactivated_at)}` : ""}
          </span>
        </div>
      </div>
      {open.length === 0 ? (
        <p className="content-compact text-default-secondary">{t_i18n("Everything was reviewed.")}</p>
      ) : (
        <ul className="space-y-2">
          {open.map((item) => (
            <li key={item.key} className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 flex-1">
                <div className="truncate content-compact" title={item.name}>
                  <Badge variant="outline" className="mr-2 content-caption">{t_i18n(label(REVIEW_ACTION_LABELS, item.action, "Moved"))}</Badge>
                  {item.name}
                </div>
                {item.params && item.action in REVIEW_DETAIL_LABELS && (
                  <p className="content-compact text-default-secondary">
                    {t_i18n(REVIEW_DETAIL_LABELS[item.action as keyof typeof REVIEW_DETAIL_LABELS], item.params)}
                  </p>
                )}
              </div>
              <div className="flex gap-1">
                <Button variant="outline" size="sm" onClick={() => mark(item.key, "keep")} disabled={resolve.isPending}>
                  {t_i18n("Mark as kept")}
                </Button>
                <Button variant="ghost" size="sm" onClick={() => mark(item.key, "reassign")} disabled={resolve.isPending}>
                  {t_i18n("Mark as reassigned")}
                </Button>
                <Button variant="ghost" size="sm" onClick={() => mark(item.key, "delete")} disabled={resolve.isPending}>
                  {t_i18n("Mark as deleted")}
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function ReviewCard() {
  const { t_i18n } = useFormatter();
  const { data, isLoading } = useDeactivations();
  const pending = (data ?? []).filter((episode) => episode.open_review_count > 0);
  return (
    <Card data-testid="deactivation-review">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Icon name="list-checks" size={16} aria-hidden />
          {t_i18n("Deactivation review")}
        </CardTitle>
        <CardDescription>
          {t_i18n("What deactivating an account moved, disabled or kept. Mark each item once you have checked it; the account's group memberships are kept for audit.")}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {isLoading && <Spinner size="sm" />}
        {!isLoading && pending.length === 0 && (
          <p className="content-compact text-default-secondary">{t_i18n("Nothing to review.")}</p>
        )}
        {pending.map((episode) => (
          <EpisodeRow key={episode.id} episode={episode} />
        ))}
      </CardContent>
    </Card>
  );
}

export function ProvisioningSection() {
  return (
    <div className="space-y-6">
      <ScimCard />
      <ReviewCard />
      <ActivityCard />
    </div>
  );
}
