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
 * Which nodes make up a loop, and the single line that goes around them.
 *
 * Selecting any member of a loop draws a marching outline around the whole of
 * it. A For each body never wires back, so there is no geometric cycle to
 * follow: the line is the outer boundary of the member cards, joined by
 * corridors along their wires, which hugs the members and leaves the rest of
 * the canvas out.
 */

export interface LoopGraphNode {
  id: string;
  kind: string;
}

export interface LoopGraphEdge {
  source: string;
  target: string;
  sourceHandle?: string | null;
  /** Capability wiring is not control flow and never extends a loop. */
  capability?: boolean;
}

export interface Rect {
  x: number;
  y: number;
  width: number;
  height: number;
}

type Point = [number, number];

/** Each loop node's members: itself plus everything reachable from its body port. */
export function loopMembers(
  nodes: LoopGraphNode[],
  edges: LoopGraphEdge[],
  bodyPorts: Record<string, string>,
): Map<string, Set<string>> {
  const loops = new Map<string, Set<string>>();
  for (const node of nodes) {
    const port = bodyPorts[node.kind];
    if (!port) continue;
    const queue = edges
      .filter((e) => e.source === node.id && (e.sourceHandle ?? "") === port)
      .map((e) => e.target);
    if (queue.length === 0) continue;
    // Seeded with the loop itself, so a body wiring back never walks on to `done`.
    const members = new Set([node.id]);
    while (queue.length > 0) {
      const id = queue.pop()!;
      if (members.has(id)) continue;
      members.add(id);
      for (const edge of edges) {
        if (edge.source === id && !edge.capability) queue.push(edge.target);
      }
    }
    loops.set(node.id, members);
  }
  return loops;
}

/**
 * The loops to outline for a selection: a selected loop node shows its own,
 * any other node the innermost (smallest) loop it belongs to.
 */
export function selectedLoops(
  loops: Map<string, Set<string>>,
  selectedIds: string[],
): string[] {
  const picked = new Set<string>();
  for (const id of selectedIds) {
    if (loops.has(id)) {
      picked.add(id);
      continue;
    }
    let best: [string, number] | undefined;
    for (const [loopId, members] of loops) {
      if (members.has(id) && (!best || members.size < best[1])) {
        best = [loopId, members.size];
      }
    }
    if (best) picked.add(best[0]);
  }
  return [...picked];
}

const center = (r: Rect): Point => [r.x + r.width / 2, r.y + r.height / 2];

const inflate = (r: Rect, by: number): Rect => ({
  x: r.x - by,
  y: r.y - by,
  width: r.width + 2 * by,
  height: r.height + 2 * by,
});

/** A band of half-width `half` along an axis-aligned segment. */
const band = (a: Point, b: Point, half: number): Rect => ({
  x: Math.min(a[0], b[0]) - half,
  y: Math.min(a[1], b[1]) - half,
  width: Math.abs(a[0] - b[0]) + 2 * half,
  height: Math.abs(a[1] - b[1]) + 2 * half,
});

/** Rectangles joining two cards: one straight band when they face each other,
 *  so a few pixels of misalignment never shows as a step, otherwise an elbow. */
function corridor(a: Rect, b: Rect, half: number): Rect[] {
  const [ax, ay] = center(a);
  const [bx, by] = center(b);
  const top = Math.max(a.y, b.y);
  const bottom = Math.min(a.y + a.height, b.y + b.height);
  if (bottom - top >= 2 * half) {
    const y = (top + bottom) / 2;
    return [band([ax, y], [bx, y], half)];
  }
  const left = Math.max(a.x, b.x);
  const right = Math.min(a.x + a.width, b.x + b.width);
  if (right - left >= 2 * half) {
    const x = (left + right) / 2;
    return [band([x, ay], [x, by], half)];
  }
  const midX = (ax + bx) / 2;
  return [
    band([ax, ay], [midX, ay], half),
    band([midX, ay], [midX, by], half),
    band([midX, by], [bx, by], half),
  ];
}

/** Outer boundaries of a union of rectangles, clockwise on screen. Holes are
 *  dropped: only the circumference is drawn. */
export function outerBoundaries(rects: Rect[]): Point[][] {
  const axis = (values: number[]) => [...new Set(values)].sort((a, b) => a - b);
  const xs = axis(rects.flatMap((r) => [r.x, r.x + r.width]));
  const ys = axis(rects.flatMap((r) => [r.y, r.y + r.height]));
  const filled = new Set<string>();
  for (const r of rects) {
    for (let i = xs.indexOf(r.x); i < xs.indexOf(r.x + r.width); i++) {
      for (let j = ys.indexOf(r.y); j < ys.indexOf(r.y + r.height); j++) {
        filled.add(`${i},${j}`);
      }
    }
  }

  // Directed cell sides facing an empty neighbour, in grid indices.
  const out = new Map<string, Point[]>();
  const side = (from: Point, to: Point) => {
    const key = from.join(",");
    out.set(key, [...(out.get(key) ?? []), to]);
  };
  for (const cell of filled) {
    const [i, j] = cell.split(",").map(Number);
    if (!filled.has(`${i},${j - 1}`)) side([i, j], [i + 1, j]);
    if (!filled.has(`${i + 1},${j}`)) side([i + 1, j], [i + 1, j + 1]);
    if (!filled.has(`${i},${j + 1}`)) side([i + 1, j + 1], [i, j + 1]);
    if (!filled.has(`${i - 1},${j}`)) side([i, j + 1], [i, j]);
  }

  const loops: Point[][] = [];
  for (const [startKey, targets] of out) {
    while (targets.length > 0) {
      const start = startKey.split(",").map(Number) as Point;
      const points: Point[] = [start];
      let previous = start;
      let current = targets.pop()!;
      while (current.join(",") !== startKey) {
        points.push(current);
        const options = out.get(current.join(","))!;
        // Where two cells touch by a corner, turning right keeps the walk on
        // the same one.
        const dx = current[0] - previous[0];
        const dy = current[1] - previous[1];
        const right = options.findIndex(
          (o) => o[0] - current[0] === -dy && o[1] - current[1] === dx,
        );
        previous = current;
        current = options.splice(right === -1 ? 0 : right, 1)[0];
      }
      const corners = points
        .filter((_, k) => {
          const a = points[(k + points.length - 1) % points.length];
          const b = points[(k + 1) % points.length];
          return !(a[0] === b[0] || a[1] === b[1]);
        })
        .map(([i, j]): Point => [xs[i], ys[j]]);
      const area = corners.reduce((sum, [x, y], k) => {
        const [nx, ny] = corners[(k + 1) % corners.length];
        return sum + x * ny - nx * y;
      }, 0);
      if (area > 0) loops.push(corners);
    }
  }
  return loops;
}

/** A closed SVG path through `points`, its corners rounded. */
function roundedPath(points: Point[], radius: number): string {
  const toward = (from: Point, to: Point): string => {
    const length = Math.hypot(to[0] - from[0], to[1] - from[1]);
    const t = Math.min(radius, length / 2) / length;
    return `${from[0] + (to[0] - from[0]) * t} ${from[1] + (to[1] - from[1]) * t}`;
  };
  const parts = points.map((p, k) => {
    const before = points[(k + points.length - 1) % points.length];
    const after = points[(k + 1) % points.length];
    return `${k === 0 ? "M" : "L"} ${toward(p, before)} Q ${p[0]} ${p[1]} ${toward(p, after)}`;
  });
  return `${parts.join(" ")} Z`;
}

const PADDING = 14;
const CORRIDOR_HALF = 14;
const CORNER_RADIUS = 10;

/** The outline of one loop: member cards plus the wires between them. */
export function loopContourPath(
  members: Set<string>,
  rects: Map<string, Rect>,
  edges: LoopGraphEdge[],
): string {
  const shapes: Rect[] = [];
  for (const id of members) {
    const rect = rects.get(id);
    if (rect) shapes.push(inflate(rect, PADDING));
  }
  for (const edge of edges) {
    if (edge.capability) continue;
    if (!members.has(edge.source) || !members.has(edge.target)) continue;
    const a = rects.get(edge.source);
    const b = rects.get(edge.target);
    if (a && b) shapes.push(...corridor(a, b, CORRIDOR_HALF));
  }
  return outerBoundaries(shapes)
    .map((points) => roundedPath(points, CORNER_RADIUS))
    .join(" ");
}
