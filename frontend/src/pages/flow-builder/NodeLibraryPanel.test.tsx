import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { testQueryClient, withProviders } from "@/testing/providers";
import type { FlowNodeCatalog, FlowNodeKind } from "@/types";
import { NodeLibraryPanel } from "./NodeLibraryPanel";

const ai = vi.hoisted(() => ({ reason: null as string | null }));

vi.mock("@/lib/api", () => ({ api: { get: vi.fn() } }));
vi.mock("@/hooks/useAiDisabled", () => ({ useAiDisabledReason: () => ai.reason }));

const kind = (id: string, label: string, requiresAi = false): FlowNodeKind => ({
  kind: id,
  category: "actions",
  label,
  description: `${label} description`,
  icon: "",
  inputs: [],
  outputs: [],
  config_fields: [],
  output_variables: [],
  is_annotation: false,
  requires_ai: requiresAi,
  searchable_terms: [],
});

const catalog: FlowNodeCatalog = {
  categories: [{ id: "actions", label: "Actions" }],
  node_kinds: [kind("action.http", "HTTP request"), kind("agent.run", "Ask an agent", true)],
  unavailable_node_kinds: [{ ...kind("util.code", "Run code"), unavailable_reason: "code_interpreter_disabled" }],
  edge_kinds: [],
  sources: {},
  limits: { max_nodes: 1, max_edges: 1 },
};

function show(onPlace = vi.fn()) {
  render(
    <NodeLibraryPanel catalog={catalog} collapsed={false} onCollapsedChange={vi.fn()} onPlace={onPlace} />,
    { wrapper: withProviders(testQueryClient()) },
  );
  return onPlace;
}

const entry = (label: string) => screen.getByText(label).closest("button")!;

describe("NodeLibraryPanel unavailable section", () => {
  afterEach(() => {
    cleanup();
    ai.reason = null;
  });

  it("lists a switched-off node disabled, saying why on hover", async () => {
    const onPlace = show();

    expect(screen.getByRole("button", { name: /Unavailable/ })).toBeTruthy();
    expect(entry("Run code").disabled).toBe(true);
    expect(entry("Ask an agent").disabled).toBe(false);

    await userEvent.hover(entry("Run code").parentElement!);
    expect(
      (await screen.findAllByText("The code interpreter is disabled by the platform administrator."))[0],
    ).toBeTruthy();
    expect(onPlace).not.toHaveBeenCalled();
  });

  it("moves the nodes that need AI there while AI is disabled", async () => {
    ai.reason = "AI is off.";
    show();

    expect(entry("Ask an agent").disabled).toBe(true);
    expect(entry("HTTP request").disabled).toBe(false);

    await userEvent.hover(entry("Ask an agent").parentElement!);
    expect((await screen.findAllByText("AI is off."))[0]).toBeTruthy();
  });

  it("keeps the section for a search only unavailable nodes match", async () => {
    show();

    await userEvent.type(screen.getByPlaceholderText("Search nodes..."), "run code");

    expect(screen.queryByText("HTTP request")).toBeNull();
    expect(entry("Run code").disabled).toBe(true);
    expect(screen.queryByText("No nodes matching your search")).toBeNull();
  });
});
