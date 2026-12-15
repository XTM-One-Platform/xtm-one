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

/**
 * A table drawn as a Kanban (`xtm.kanban`, `viz/kanban.ts`): lanes side by
 * side, scrolled across, each its name, how many rows it holds and its cards,
 * scrolled within the widget's height.
 *
 * A card shows its title, its subtitle and its badge (the design system's
 * `Chip`); an alert card is marked by the error colour. With the dashboard's
 * interactions (`onSelect`) a click hands the row to them; otherwise a card
 * opens its link - a platform path, or an external one checked again
 * (`dataHref`) - in a new tab; a card without one does not open.
 */
import type { ReactNode } from "react";
import { Chip } from "@filigran/design-system";

import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { WidgetRowsData } from "@/types";

import { kanbanLanes, readKanbanOptions, type KanbanCard } from "../viz/kanban";
import { textRow } from "../viz/shapes";
import { clickable, useChartEvents } from "./common";
import { dataHref } from "./links";

const CARD_CLASS = "flex min-w-0 flex-col gap-1 rounded-sm border border-elevation-subtle bg-elevation-default p-3";

function CardFrame({ card, laneField, children }: { card: KanbanCard; laneField: string; children: ReactNode }) {
  const { onSelect } = useChartEvents();
  const className = cn(CARD_CLASS, card.alert && "border-l-2 border-l-feedback-error-primary");
  if (onSelect) {
    const click = clickable(onSelect, { name: laneField, value: card.title, row: textRow(card.row) });
    return (
      <div {...click} className={cn(className, click.className)} data-kanban-card="">
        {children}
      </div>
    );
  }
  const href = dataHref(card.link);
  if (!href) {
    return (
      <div className={cn(className, "cursor-default")} data-kanban-card="">
        {children}
      </div>
    );
  }
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className={cn(className, "hover:bg-elevation-hover")} aria-label={card.title} data-kanban-card="">
      {children}
    </a>
  );
}

/** The rows as lanes of cards, scrolled within `height`. */
export default function KanbanView({ data, options, height }: { data: WidgetRowsData; options: Record<string, unknown>; height: number }) {
  const { t_i18n } = useFormatter();
  const read = readKanbanOptions(options);
  const lanes = kanbanLanes(data, read);
  return (
    <div className="flex min-w-0 gap-3 overflow-x-auto pb-2" style={{ maxHeight: height }} data-kanban="">
      {lanes.map((lane) => (
        <section key={lane.key} className="flex w-64 shrink-0 flex-col gap-2 rounded-sm bg-elevation-heading p-2" aria-label={lane.key || t_i18n("No value")}>
          <header className="flex items-center justify-between gap-2 px-1">
            <span className="truncate content-compact font-semibold text-default-primary">{lane.key || t_i18n("No value")}</span>
            <span className="content-caption text-default-secondary" data-kanban-count="">
              {lane.total}
            </span>
          </header>
          <div className="flex min-h-0 flex-col gap-2 overflow-y-auto">
            {lane.cards.map((card, index) => (
              <CardFrame key={index} card={card} laneField={read.laneField ?? ""}>
                {(card.badge || card.subtitle) && (
                  <span className="flex min-w-0 items-center gap-2">
                    {card.subtitle && <span className="truncate content-caption text-default-secondary">{card.subtitle}</span>}
                    {card.badge && <Chip label={card.badge} size="sm" className="ml-auto min-w-0 max-w-[50%]" />}
                  </span>
                )}
                <span className="line-clamp-3 content-compact text-default-primary">{card.title}</span>
              </CardFrame>
            ))}
            {lane.total > lane.cards.length && (
              <span className="px-1 content-caption text-default-secondary">
                {t_i18n("{shown} of {total}", { shown: lane.cards.length, total: lane.total })}
              </span>
            )}
          </div>
        </section>
      ))}
    </div>
  );
}
