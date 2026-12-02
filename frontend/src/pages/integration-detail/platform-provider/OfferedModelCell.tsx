import { Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { ProviderFeed } from "./useProviderFeed";

/** Width of the "Offered" column: the switch and the default-model star. */
export const OFFERED_COLUMN_WIDTH = 112;

/**
 * Whether the platform provider offers a model: a switch and the star that
 * makes it the provider's default while the selection can be edited, a badge
 * otherwise.
 */
export function OfferedModelCell({ feed, modelId }: { feed: ProviderFeed; modelId: string }) {
  const { t_i18n } = useFormatter();
  const on = feed.selected.has(modelId);
  if (!feed.editable) {
    return on ? <Badge variant="cyan" className="whitespace-nowrap">{t_i18n("Offered")}</Badge> : <span className="text-default-secondary">—</span>;
  }
  const isDefault = feed.defaultModel === modelId;
  return (
    <>
      <Switch checked={on} onCheckedChange={(next) => feed.toggle(modelId, next)} aria-label={t_i18n("Offer this model on the platform")} />
      <Tip content={isDefault ? t_i18n("Default model of the provider") : t_i18n("Make it the provider's default model")}>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onClick={() => feed.setDefaultModel(modelId)}
          disabled={!on}
          aria-pressed={isDefault}
          aria-label={t_i18n("Default model of the provider")}
          className={isDefault ? "text-feedback-warning-primary" : "text-default-secondary"}
        >
          <Icon name="star" size={16} className={cn(isDefault && "fill-feedback-alert-primary")} />
        </Button>
      </Tip>
    </>
  );
}

/** The bar that saves or discards a changed selection, while the provider exists and may be edited. */
export function FeedSaveBar({ feed }: { feed: ProviderFeed }) {
  const { t_i18n } = useFormatter();
  if (!feed.provider || !feed.dirty || !feed.editable) return null;
  return (
    <div className="sticky bottom-4 z-10 flex items-center justify-between gap-3 rounded-sm border border-accent/30 layer-1 bg-elevation-default px-4 py-3 shadow-overlay">
      <p className="content-base">
        {t_i18n("{count, plural, one {# model offered} other {# models offered}}", { count: feed.selected.size })}
        <span className="text-default-secondary"> · {t_i18n("Not saved yet")}</span>
      </p>
      <div className="flex items-center gap-2">
        <Button variant="ghost" size="sm" onClick={feed.discard} disabled={feed.busy}>
          {t_i18n("Discard")}
        </Button>
        <Button size="sm" onClick={feed.save} disabled={feed.busy}>
          {feed.busy ? t_i18n("Saving...") : t_i18n("Save models")}
        </Button>
      </div>
    </div>
  );
}
