// SPDX-License-Identifier: Apache-2.0

/**
 * What a signal source produces, drawn (#7468): the tiles of its page, and the icons of the Sources list and the Add
 * source dialog. The words, icons and links are `produced-items.ts`.
 */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CompactFigure } from "@/components/ui/compact-figure";
import { Tip } from "@/components/ui/tooltip";
import type { CtemAddedSource } from "@/hooks/api/useCtemSignalsApi";
import { useNow } from "@/hooks/useTick";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { CLICKABLE_FACT_TILE_CLASS, FACT_TILE_CLASS } from "../fact-tile";
import { producedInventoryHref, producedItemIcon, producedItemLabel, producedSignalsHref } from "./produced-items";
import { utcDayStart } from "./signals-overview-model";

/** The window of the counts, as the Overview's. */
const WINDOW_DAYS = 30;

/** A count of signals drawn compact, its exact value on hover; a dash when it was not read, never zero (#7468). */
export function SignalCount({ value, testId }: { value: number | null | undefined; testId?: string }) {
  const { t_i18n } = useFormatter();
  const { count, exactCount } = useNumberFormat();
  if (value === null) {
    return (
      <span className="text-default-secondary" data-testid={testId}>
        <span aria-hidden>-</span>
        <span className="sr-only">{t_i18n("Not read")}</span>
      </span>
    );
  }
  return (
    <CompactFigure className="tabular-nums" exact={exactCount(value ?? 0)} testId={testId}>
      {count(value ?? 0)}
    </CompactFigure>
  );
}

/** The icons of what a source produces, each named on hover and to a screen reader; one that is off is greyed out. */
export function ProducedIcons({ items, className }: { items: readonly { item: string; on: boolean }[]; className?: string }) {
  const { t_i18n } = useFormatter();
  return (
    <span className={cn("flex flex-wrap items-center gap-1.5", className)} data-testid="ctem-produced-icons">
      {items.map(({ item, on }) => {
        const label = t_i18n(producedItemLabel(item));
        const name = on ? label : t_i18n("{item}: off", { item: label });
        return (
          <Tip key={item} content={name}>
            <span role="img" aria-label={name} className="inline-flex shrink-0" data-item={item} data-on={on}>
              <Icon name={producedItemIcon(item)} size={16} className={on ? "text-accent" : "text-default-disabled"} aria-hidden />
            </span>
          </Tip>
        );
      })}
    </span>
  );
}

/** One item: a link to what it holds when there is a page for it, greyed out and "Off" when it is not used. */
function ProducedTile({ item, on, href, children }: { item: string; on: boolean; href: string | null; children?: ReactNode }) {
  const { t_i18n } = useFormatter();
  const content = (
    <>
      <Icon name={producedItemIcon(item)} size={20} className={cn("shrink-0", on ? "text-accent" : "text-default-disabled")} aria-hidden />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className={cn("content-base break-words", !on && "text-default-secondary")}>{t_i18n(producedItemLabel(item))}</span>
        {!on && <span className="content-caption text-default-secondary">{t_i18n("Off")}</span>}
      </span>
      {children && <span className={cn("shrink-0", !on && "text-default-secondary")}>{children}</span>}
    </>
  );
  const shared = { "data-testid": "ctem-produced-tile", "data-item": item, "data-on": on };
  if (href) {
    return (
      <Link to={href} className={cn(CLICKABLE_FACT_TILE_CLASS, "h-full")} {...shared}>
        {content}
      </Link>
    );
  }
  return (
    <div className={cn("flex h-full min-w-0 items-center gap-2 px-3 py-2", FACT_TILE_CLASS)} {...shared}>
      {content}
    </div>
  );
}

function TileGroup({ title, hint, children }: { title: string; hint?: string; children: ReactNode }) {
  return (
    <section className="space-y-2" aria-label={title}>
      <h3 className="content-caption text-default-secondary">{hint ?? title}</h3>
      <ul className="grid grid-cols-1 gap-2 @md:grid-cols-2 @3xl:grid-cols-4">{children}</ul>
    </section>
  );
}

/** The Produces card of a source page: its signals with their own count, then the inventory it feeds. */
export function ProducedCard({ source, onRetry }: { source: CtemAddedSource; onRetry: () => void }) {
  const { t_i18n } = useFormatter();
  // From the start of a UTC day, as the Overview's window, so the links hold for the day.
  const since = new Date(utcDayStart(useNow(), WINDOW_DAYS - 1)).toISOString();
  const signals = source.produces ?? [];
  const inventory = source.inventory ?? [];
  return (
    <Card data-testid="ctem-signal-source-produces">
      <CardHeader>
        <CardTitle>{t_i18n("Produces")}</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4 @container">
        {source.signals_unread && (
          <p role="alert" className="content-base text-feedback-error-primary" data-testid="ctem-signal-source-unread">
            {t_i18n("The signals of this source could not be read. Try again in a moment.")}{" "}
            <button type="button" className="underline" onClick={onRetry}>
              {t_i18n("Retry")}
            </button>
          </p>
        )}
        {signals.length === 0 && inventory.length === 0 && <p className="content-base text-default-secondary">{t_i18n("None")}</p>}
        {signals.length > 0 && (
          <TileGroup title={t_i18n("Signals")} hint={t_i18n("Signals (30 days)")}>
            {signals.map((row) => (
              <li key={row.item}>
                {/* Off with signals still in the window: they stay one click away. */}
                <ProducedTile item={row.item} on={row.on} href={row.on || row.signals_30d ? producedSignalsHref(source.provider, row, since) : null}>
                  <SignalCount value={row.signals_30d} />
                </ProducedTile>
              </li>
            ))}
          </TileGroup>
        )}
        {inventory.length > 0 && (
          <TileGroup title={t_i18n("Inventory")}>
            {inventory.map((row) => (
              <li key={row.item}>
                <ProducedTile item={row.item} on={row.on} href={row.on ? producedInventoryHref(source.provider, row.item) : null} />
              </li>
            ))}
          </TileGroup>
        )}
      </CardContent>
    </Card>
  );
}
