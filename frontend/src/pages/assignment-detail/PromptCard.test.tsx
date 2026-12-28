// The warning of a tool check on a tool that may answer plain text only (#7083).

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { Assignment } from "@/types";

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

const assignment = (textTools?: string[]) =>
  ({
    id: "a1",
    name: "Watch",
    prompt: "Do it",
    activation_prompt: null,
    activation_check: { tool: "list_agents", arguments: {}, condition: "non_empty" },
    activation_check_text_tools: textTools,
  }) as unknown as Assignment;

const card = (textTools?: string[]) =>
  renderWithProviders(<PromptCard assignment={assignment(textTools)} canManage={false} onUpdate={vi.fn()} />);

describe("PromptCard tool check", () => {
  it("names the tools whose answer may not be evaluated", () => {
    card(["list_agents", "web_fetch"]);
    const notice = screen.getByTestId("tool-check-text-only");
    expect(notice.textContent).toContain("This check may never be evaluated");
    expect(notice.textContent).toContain("list_agents, web_fetch");
  });

  it("shows no warning when every tool answers data", () => {
    card([]);
    expect(screen.getByText("Tool Check")).toBeTruthy();
    expect(screen.queryByTestId("tool-check-text-only")).toBeNull();
  });
});
