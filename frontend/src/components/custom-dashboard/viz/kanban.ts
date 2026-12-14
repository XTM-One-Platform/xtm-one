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
 * A table drawn as a Kanban (`xtm.kanban`), apart from its drawing: one lane
 * per value of a column (`laneField`), a card per row.
 *
 * Unset, the lane is the first text column and the card's title the next text
 * column. `laneOrder` puts these lanes first, in this order, the others after
 * as the rows meet them; with `showEmptyLanes` a lane of `laneOrder` no row
 * fills is drawn empty. A lane shows `cardsPerLane` cards at most (20) and
 * says how many it holds. A row with no value in the lane column goes to a
 * lane with no name. `alertField` marks a card whose cell reads as true (an
 * overdue task).
 *
 * Pure, type-only imports: runs on `node --test`.
 */
import type { WidgetRowsData } from "@/types";

import { cellText } from "./shapes.ts";

type Row = WidgetRowsData["rows"][number];

export const DEFAULT_CARDS_PER_LANE = 20;
const MAX_CARDS_PER_LANE = 100;

export interface KanbanOptions {
  laneField?: string;
  titleField?: string;
  subtitleField?: string;
  badgeField?: string;
  linkField?: string;
  alertField?: string;
  laneOrder: string[];
  cardsPerLane: number;
  showEmptyLanes: boolean;
}

export interface KanbanCard {
  row: Row;
  title: string;
  subtitle?: string;
  badge?: string;
  /** The link the card opens: the row's own (`_url`), else the link column's. */
  link?: string;
  alert: boolean;
}

export interface KanbanLane {
  /** The value of the lane column; "" for the rows that have none. */
  key: string;
  cards: KanbanCard[];
  /** How many rows the lane holds, shown or not. */
  total: number;
}

const field = (value: unknown): string | undefined => (typeof value === "string" && value.trim() ? value.trim() : undefined);

export function readKanbanOptions(options: Record<string, unknown>): KanbanOptions {
  const cards = options.cardsPerLane;
  return {
    laneField: field(options.laneField),
    titleField: field(options.titleField),
    subtitleField: field(options.subtitleField),
    badgeField: field(options.badgeField),
    linkField: field(options.linkField),
    alertField: field(options.alertField),
    laneOrder: Array.isArray(options.laneOrder) ? options.laneOrder.filter((lane): lane is string => typeof lane === "string") : [],
    cardsPerLane:
      typeof cards === "number" && Number.isFinite(cards) ? Math.min(MAX_CARDS_PER_LANE, Math.max(1, Math.round(cards))) : DEFAULT_CARDS_PER_LANE,
    showEmptyLanes: options.showEmptyLanes === true,
  };
}

/** The columns a Kanban reads when its options name none: the first two text columns, as lane and title. */
function defaultFields(data: WidgetRowsData): { lane?: string; title?: string } {
  const text = data.columns.filter((column) => column.kind !== "number").map((column) => column.key);
  return { lane: text[0], title: text[1] ?? text[0] };
}

const TRUE_WORDS = new Set(["true", "yes", "1"]);

/** Whether a cell reads as true: the boolean itself, or its words ("true", "yes", "1"). */
export const isTrue = (cell: unknown): boolean => cell === true || TRUE_WORDS.has(cellText(cell).trim().toLowerCase());

/** The rows in lanes: `laneOrder` first, then the others as the rows meet them. */
export function kanbanLanes(data: WidgetRowsData, options: KanbanOptions): KanbanLane[] {
  const defaults = defaultFields(data);
  const laneField = options.laneField ?? defaults.lane;
  const titleField = options.titleField ?? defaults.title;
  const lanes = new Map<string, KanbanLane>();
  const lane = (key: string): KanbanLane => {
    let found = lanes.get(key);
    if (!found) {
      found = { key, cards: [], total: 0 };
      lanes.set(key, found);
    }
    return found;
  };
  if (options.showEmptyLanes) options.laneOrder.forEach(lane);
  for (const row of data.rows) {
    const into = lane(laneField ? cellText(row[laneField]).trim() : "");
    into.total += 1;
    if (into.cards.length >= options.cardsPerLane) continue;
    const text = (key: string | undefined) => (key ? cellText(row[key]).trim() || undefined : undefined);
    const linked = options.linkField ? cellText(row[options.linkField]).trim() : "";
    into.cards.push({
      row,
      title: text(titleField) ?? "",
      subtitle: text(options.subtitleField),
      badge: text(options.badgeField),
      link: row._url || linked || undefined,
      alert: options.alertField ? isTrue(row[options.alertField]) : false,
    });
  }
  const rank = (key: string) => {
    const at = options.laneOrder.indexOf(key);
    return at < 0 ? options.laneOrder.length : at;
  };
  const met = [...lanes.keys()];
  return [...lanes.values()].sort((a, b) => rank(a.key) - rank(b.key) || met.indexOf(a.key) - met.indexOf(b.key));
}
