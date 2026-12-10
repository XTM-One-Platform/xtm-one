import type { ReactElement } from "react";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import { deprecatedHandoversSentence, unreachedByReader } from "@/lib/deprecated-handovers";
import { DeprecatedHandoversNotice } from "./DeprecatedHandoversNotice";

const render = (ui: ReactElement, options?: Parameters<typeof renderWithProviders>[1]) =>
  renderWithProviders(<MemoryRouter>{ui}</MemoryRouter>, options);

const t = (id: string, values?: Record<string, string | number>) =>
  // The English catalog is the id itself: enough to check what is interpolated.
  id.replace(/\{(\w+)\}/g, (_, key: string) => String(values?.[key] ?? `{${key}}`));
const list = (items: string[]) => items.join(" and ");

describe("deprecatedHandoversSentence", () => {
  it("names a target the reader may open and never one they may not", () => {
    const sentence = deprecatedHandoversSentence(
      [{ id: "a-2", name: "Triage" }, { id: "a-3", name: null }],
      t,
      list,
    );
    expect(sentence).toContain("Triage");
    expect(sentence).not.toContain("a-3");
  });
});

describe("DeprecatedHandoversNotice", () => {
  const agent = {
    id: "a-1",
    handover_agent_ids: ["a-2", "a-3"],
    deprecated_handovers: [
      { id: "a-2", name: "Triage", reason: "deprecated" as const },
      { id: "a-3", name: null, reason: "deprecated" as const },
    ],
  };

  it("renders nothing without a deprecated handover", () => {
    render(<DeprecatedHandoversNotice agent={{ id: "a-1", handover_agent_ids: ["a-2"], deprecated_handovers: [] }} canManage />);
    expect(screen.queryByTestId("deprecated-handovers-notice")).toBeNull();
  });

  it("renders nothing for a viewer who may not edit the agent", () => {
    render(<DeprecatedHandoversNotice agent={agent} canManage={false} />);
    expect(screen.queryByTestId("deprecated-handovers-notice")).toBeNull();
  });

  it("links a target the editor may open, labels the other without its name, and removes either", () => {
    render(<DeprecatedHandoversNotice agent={agent} canManage />);
    expect(screen.getByText("2 handovers of this agent are deprecated")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Triage" }).getAttribute("href")).toBe("/agents/a-2");
    expect(screen.getByText("An agent you cannot open")).toBeTruthy();
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Remove handover" })).toHaveLength(2);
  });

  it("says a handover the exposure rule refuses apart, with its own remedy", () => {
    render(
      <DeprecatedHandoversNotice
        agent={{ ...agent, deprecated_handovers: [agent.deprecated_handovers[0], { id: "a-4", name: "Intel", reason: "not_exposed" as const }] }}
        canManage
      />,
    );
    expect(screen.getByText("A handover of this agent is deprecated")).toBeTruthy();
    expect(screen.getByText("A handover of this agent is refused by its target's fleet")).toBeTruthy();
    expect(screen.getByTestId("deprecated-handovers-notice").textContent).toContain("Ask the fleet's owner to expose the target");
  });

  it("reads one handover in French", () => {
    render(<DeprecatedHandoversNotice agent={{ ...agent, deprecated_handovers: [agent.deprecated_handovers[0]] }} canManage />, { locale: "fr" });
    expect(screen.getByTestId("deprecated-handovers-notice").textContent).toContain("Un handover de cet agent est obsolète");
  });
});

describe("unreachedByReader", () => {
  it("keeps only the targets the reader may not open: the others their own turns still reach", () => {
    expect(unreachedByReader([{ id: "a-2", name: "Triage" }, { id: "a-3", name: null }]).map((target) => target.id)).toEqual(["a-3"]);
  });
});
