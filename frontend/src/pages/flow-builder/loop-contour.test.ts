/**
 * Loop membership and the outline drawn around it - `yarn test:unit`.
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  loopContourPath,
  loopMembers,
  outerBoundaries,
  selectedLoops,
} from "./loop-contour.ts";

const PORTS = { "util.loop": "each", "util.while": "body" };
const edge = (source: string, target: string, sourceHandle = "out") => ({
  source,
  target,
  sourceHandle,
});
const nodes = (...ids: string[]) =>
  ids.map((id) => ({
    id,
    kind: id.startsWith("for") ? "util.loop" : id.startsWith("while") ? "util.while" : "agent",
  }));

test("a loop is its node and its body, not what follows done", () => {
  const loops = loopMembers(
    nodes("start", "while", "a", "b", "after"),
    [
      edge("start", "while"),
      edge("while", "a", "body"),
      edge("a", "b"),
      edge("b", "while"),
      edge("while", "after", "done"),
    ],
    PORTS,
  );
  assert.deepEqual([...loops.get("while")!].sort(), ["a", "b", "while"]);
});

test("capability wiring does not extend a loop", () => {
  const loops = loopMembers(
    nodes("for", "a", "tool"),
    [edge("for", "a", "each"), { ...edge("a", "tool"), capability: true }],
    PORTS,
  );
  assert.deepEqual([...loops.get("for")!].sort(), ["a", "for"]);
});

test("a nested node picks the innermost loop, a loop node its own", () => {
  const loops = loopMembers(
    nodes("for1", "for2", "a"),
    [edge("for1", "for2", "each"), edge("for2", "a", "each")],
    PORTS,
  );
  assert.deepEqual(selectedLoops(loops, ["a"]), ["for2"]);
  assert.deepEqual(selectedLoops(loops, ["for1"]), ["for1"]);
  assert.deepEqual(selectedLoops(loops, ["elsewhere"]), []);
});

test("overlapping rectangles share one boundary", () => {
  const boundaries = outerBoundaries([
    { x: 0, y: 0, width: 10, height: 10 },
    { x: 5, y: 0, width: 10, height: 10 },
  ]);
  assert.deepEqual(boundaries, [[[0, 0], [15, 0], [15, 10], [0, 10]]]);
});

test("a hole inside the loop is not drawn", () => {
  const boundaries = outerBoundaries([
    { x: 0, y: 0, width: 30, height: 10 },
    { x: 0, y: 20, width: 30, height: 10 },
    { x: 0, y: 0, width: 10, height: 30 },
    { x: 20, y: 0, width: 10, height: 30 },
  ]);
  assert.equal(boundaries.length, 1);
  assert.equal(boundaries[0].length, 4);
});

test("members wired together are circled by a single closed line", () => {
  const d = loopContourPath(
    new Set(["for", "a", "b"]),
    new Map([
      ["for", { x: 0, y: 0, width: 240, height: 80 }],
      ["a", { x: 320, y: 150, width: 240, height: 80 }],
      ["b", { x: 640, y: 10, width: 240, height: 120 }],
    ]),
    [edge("for", "a", "each"), edge("a", "b")],
  );
  assert.equal(d.match(/M /g)?.length, 1);
  assert.ok(d.endsWith("Z"));
});
