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
 * The marching outline around the loop the selected node belongs to.
 * Display only, drawn in flow space so it follows pan, zoom and drags.
 */

import { useMemo } from "react";
import { ViewportPortal } from "@xyflow/react";
import type { CanvasEdge, CanvasNode } from "./graph-adapter";
import {
  loopContourPath,
  loopMembers,
  selectedLoops,
  type LoopGraphEdge,
  type Rect,
} from "./loop-contour";
import { LOOP_BODY_PORTS } from "./node-visuals";

/** Used for the frame or two before React Flow has measured a card. */
const FALLBACK_SIZE = { width: 240, height: 80 };

/** Canvas-space boxes: a grouped node's position is relative to its group. */
function nodeRects(nodes: CanvasNode[]): Map<string, Rect> {
  const byId = new Map(nodes.map((n) => [n.id, n]));
  return new Map(
    nodes.map((node) => {
      let { x, y } = node.position;
      let parent = node.parentId ? byId.get(node.parentId) : undefined;
      while (parent) {
        x += parent.position.x;
        y += parent.position.y;
        parent = parent.parentId ? byId.get(parent.parentId) : undefined;
      }
      return [
        node.id,
        {
          x,
          y,
          width: node.measured?.width ?? FALLBACK_SIZE.width,
          height: node.measured?.height ?? FALLBACK_SIZE.height,
        },
      ];
    }),
  );
}

export function LoopContour({
  nodes,
  edges,
}: {
  nodes: CanvasNode[];
  edges: CanvasEdge[];
}) {
  const paths = useMemo(() => {
    const selected = nodes.filter((n) => n.selected).map((n) => n.id);
    if (selected.length === 0) return [];
    const flow: LoopGraphEdge[] = edges.map((e) => ({
      source: e.source,
      target: e.target,
      sourceHandle: e.sourceHandle,
      capability: e.data?.kind === "capability",
    }));
    const loops = loopMembers(
      nodes.map((n) => ({ id: n.id, kind: n.data.kind })),
      flow,
      LOOP_BODY_PORTS,
    );
    const rects = nodeRects(nodes);
    return selectedLoops(loops, selected).map((id) => ({
      id,
      d: loopContourPath(loops.get(id)!, rects, flow),
    }));
  }, [nodes, edges]);

  if (paths.length === 0) return null;

  return (
    <ViewportPortal>
      <svg
        className="pointer-events-none absolute left-0 top-0 h-px w-px overflow-visible"
        aria-hidden
      >
        {paths.map(({ id, d }) => (
          <g key={id} data-testid={`loop-contour-${id}`}>
            <path d={d} className="flow-loop-contour-track" />
            <path d={d} className="flow-loop-contour-march" />
          </g>
        ))}
      </svg>
    </ViewportPortal>
  );
}
