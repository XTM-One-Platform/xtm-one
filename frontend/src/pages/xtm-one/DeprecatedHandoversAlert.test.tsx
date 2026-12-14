import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { DeprecatedHandoverAgent } from "@/types";

import { DeprecatedHandoversAlert } from "./DeprecatedHandoversAlert";

const listed = vi.hoisted(() => ({ agents: [] as DeprecatedHandoverAgent[] }));

vi.mock("@/hooks/api/useAgentApi", () => ({
  useAgentsWithDeprecatedHandovers: () => ({ data: listed.agents }),
}));

const draw = () =>
  renderWithProviders(
    <MemoryRouter>
      <DeprecatedHandoversAlert />
    </MemoryRouter>,
  );

describe("DeprecatedHandoversAlert", () => {
  it("renders nothing when no agent of the reader holds a deprecated handover", () => {
    listed.agents = [];
    const { container } = draw();
    expect(container.textContent).toBe("");
  });

  it("lists each agent with its count, linked to its page", () => {
    listed.agents = [
      { id: "a-1", name: "Triage desk", count: 2 },
      { id: "a-2", name: "Intel desk", count: 1 },
    ];
    draw();
    expect(screen.getByText("2 agents have deprecated handovers")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Triage desk" }).getAttribute("href")).toBe("/agents/a-1");
    expect(screen.getByText("(2 handovers)")).toBeTruthy();
    expect(screen.getByText("(1 handover)")).toBeTruthy();
  });

  it("names five agents and counts the rest", () => {
    listed.agents = Array.from({ length: 7 }, (_, i) => ({ id: `a-${i}`, name: `Desk ${i}`, count: 1 }));
    draw();
    expect(screen.getAllByRole("link").filter((link) => link.textContent?.startsWith("Desk"))).toHaveLength(5);
    expect(screen.getByText("and 2 more agents")).toBeTruthy();
  });
});
