// The warning of a tool check on a tool that may answer plain text only (#7083).

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { ActivationCheck, Assignment } from "@/types";

vi.mock("@/hooks/useAuth", () => ({
  useAuth: () => ({ user: { id: "u1", timezone: "UTC" }, isAdmin: false }),
}));
vi.mock("@/hooks/api/useAssignmentApi", () => ({
  useUpdateAssignment: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useAiDisabled", () => ({ useAiActionDisabled: () => false }));
vi.mock("@/hooks/useCredentialSharingConfirm", () => ({
  useCredentialSharingConfirm: () => [null, async () => true],
}));

const { PromptCard } = await import("./PromptCard");

const assignment = (textTools?: string[], check: Partial<ActivationCheck> = {}) =>
  ({
    id: "a1",
    name: "Watch",
    prompt: "Do it",
    activation_prompt: null,
    activation_check: { tool: "list_agents", arguments: {}, condition: "non_empty", ...check },
    activation_check_text_tools: textTools,
  }) as unknown as Assignment;

const card = (textTools?: string[], check?: Partial<ActivationCheck>) =>
  renderWithProviders(<PromptCard assignment={assignment(textTools, check)} canManage={false} onUpdate={vi.fn()} />);

const listed = (tool: string) => ({ tool, arguments: {}, condition: "non_empty" as const });

describe("PromptCard tool check", () => {
  it("names the tools whose answer may not be evaluated", () => {
    card(["list_agents", "web_fetch"]);
    const notice = screen.getByTestId("tool-check-text-only");
    expect(notice.textContent).toContain("This check may never be evaluated");
    expect(notice.textContent).toContain("list_agents, web_fetch");
  });

  it.each([
    ["the text-only tool first", { also: [listed("list_work_items")] }],
    ["the text-only tool second", { tool: "list_work_items", also: [listed("list_agents")] }],
  ])("says the other checks decide on a mixed `also` chain, %s", (_case, check) => {
    card(["list_agents"], check);
    const notice = screen.getByTestId("tool-check-text-only");
    expect(notice.textContent).toContain("Part of this check may never be evaluated");
    expect(notice.textContent).toContain("May answer plain text only: list_agents.");
    expect(notice.textContent).toContain("only the other checks decide whether a run starts");
    expect(notice.textContent).not.toContain("every run starts");
  });

  it.each([
    ["a single check", ["list_agents"], {}],
    ["an `or` list", ["list_agents"], { or: [listed("list_work_items")] }],
    ["an `also` chain of text-only tools", ["list_agents", "web_fetch"], { also: [listed("web_fetch")] }],
  ])("says every run starts on %s", (_case, tools, check) => {
    card(tools, check);
    const notice = screen.getByTestId("tool-check-text-only");
    expect(notice.textContent).toContain("This check may never be evaluated");
    expect(notice.textContent).toContain("every run starts");
  });

  it("shows no warning when every tool answers data", () => {
    card([]);
    expect(screen.getByText("Tool Check")).toBeTruthy();
    expect(screen.queryByTestId("tool-check-text-only")).toBeNull();
  });
});
