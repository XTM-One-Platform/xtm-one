/**
 * A table drawn as a Kanban (`viz/kanban.ts`): its lanes, their order, the
 * cards each holds - `yarn test:unit`.
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import type { WidgetRowsData } from "@/types";

import { DEFAULT_CARDS_PER_LANE, isTrue, kanbanLanes, readKanbanOptions } from "./kanban.ts";

const data = (rows: Record<string, unknown>[], keys = ["status", "title", "id", "type", "overdue"]): WidgetRowsData =>
  ({ columns: keys.map((key) => ({ key, label: key })), rows, total: null }) as WidgetRowsData;

const DOCS = data([
  { status: "review", title: "Login", id: "PRD-1", type: "prd", overdue: "True" },
  { status: "draft", title: "Logout", id: "RFC-2", type: "rfc", overdue: "False" },
  { status: "review", title: "Search", id: "PRD-3", type: "prd" },
  { title: "Loose", id: "ADR-4", type: "adr" },
]);

test("unset options read the first text columns as lane and title", () => {
  const options = readKanbanOptions({});
  assert.equal(options.cardsPerLane, DEFAULT_CARDS_PER_LANE);
  const lanes = kanbanLanes(DOCS, options);
  assert.deepEqual(
    lanes.map((lane) => [lane.key, lane.cards.map((card) => card.title)]),
    [
      ["review", ["Login", "Search"]],
      ["draft", ["Logout"]],
      ["", ["Loose"]],
    ],
  );
});

test("the lanes of laneOrder come first, in that order, and may be drawn empty", () => {
  const options = readKanbanOptions({ laneField: "status", laneOrder: ["draft", "review", "approved"] });
  assert.deepEqual(kanbanLanes(DOCS, options).map((lane) => lane.key), ["draft", "review", ""]);
  const withEmpty = readKanbanOptions({ laneField: "status", laneOrder: ["draft", "review", "approved"], showEmptyLanes: true });
  assert.deepEqual(kanbanLanes(DOCS, withEmpty).map((lane) => [lane.key, lane.total]), [["draft", 1], ["review", 2], ["approved", 0], ["", 1]]);
});

test("a card carries its subtitle, badge and alert, and a lane says how many rows it holds past its cards", () => {
  const options = readKanbanOptions({ laneField: "status", titleField: "title", subtitleField: "id", badgeField: "type", alertField: "overdue", cardsPerLane: 1 });
  const review = kanbanLanes(DOCS, options)[0];
  assert.equal(review.total, 2);
  assert.deepEqual(
    review.cards.map(({ title, subtitle, badge, alert }) => ({ title, subtitle, badge, alert })),
    [{ title: "Login", subtitle: "PRD-1", badge: "prd", alert: true }],
  );
});

test("a card opens the row's own link, else its link column's", () => {
  const rows = data([{ status: "a", title: "x", url: "https://example.org/x", _url: "/agents/1" }, { status: "a", title: "y", url: "https://example.org/y" }], ["status", "title", "url"]);
  const cards = kanbanLanes(rows, readKanbanOptions({ linkField: "url" }))[0].cards;
  assert.deepEqual(cards.map((card) => card.link), ["/agents/1", "https://example.org/y"]);
});

test("options out of bounds are brought back in", () => {
  assert.equal(readKanbanOptions({ cardsPerLane: 0 }).cardsPerLane, 1);
  assert.equal(readKanbanOptions({ cardsPerLane: 500 }).cardsPerLane, 100);
  assert.deepEqual(readKanbanOptions({ laneOrder: ["a", 3, "b"] }).laneOrder, ["a", "b"]);
  assert.equal(readKanbanOptions({ laneField: "  " }).laneField, undefined);
  assert.ok(isTrue(true) && isTrue("yes") && isTrue("True") && !isTrue("False") && !isTrue(undefined));
});
