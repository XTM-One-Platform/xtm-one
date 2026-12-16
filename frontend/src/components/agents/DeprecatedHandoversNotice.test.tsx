import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import { deprecatedHandoversSentence, unreachedByReader } from "@/lib/deprecated-handovers";
import { DeprecatedHandoversNotice, RunProfileDeprecatedHandoversNotice } from "./DeprecatedHandoversNotice";

const saved = vi.hoisted(() => ({ calls: [] as unknown[] }));

vi.mock("@/hooks/api/useAgentApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAgentApi")>()),
  useUpdateAgent: () => ({
    isPending: false,
    mutate: (body: unknown, options?: { onSuccess?: () => void }) => {
      saved.calls.push(body);
      options?.onSuccess?.();
    },
  }),
}));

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
    expect(sentence).toContain("an agent you cannot open");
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
    expect(screen.getAllByRole("button", { name: /^Remove the handover to / })).toHaveLength(2);
    // Each button names its target, or says the viewer cannot open it.
    expect(screen.getByRole("button", { name: "Remove the handover to Triage" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Remove the handover to an agent you cannot open" })).toBeTruthy();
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

  it("follows the server's reached flag: an administrator is named a target their turns do not reach", () => {
    expect(
      unreachedByReader([
        { id: "a-2", name: "Triage", reached: false },
        { id: "a-3", name: "Intel", reached: true },
      ]).map((target) => target.id),
    ).toEqual(["a-2"]);
  });
});

describe("DeprecatedHandoversNotice, removing", () => {
  it("never sends a removed handover back with the next Remove, before the agent refetches", () => {
    saved.calls = [];
    render(
      <DeprecatedHandoversNotice
        agent={{
          id: "a-1",
          handover_agent_ids: ["a-2", "a-3", "a-4"],
          deprecated_handovers: [
            { id: "a-2", name: "Triage", reason: "deprecated" },
            { id: "a-3", name: "Intel", reason: "deprecated" },
          ],
        }}
        canManage
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: /^Remove the handover to / })[0]);
    // The removed row is gone at once; the other is removed with the first still out.
    expect(screen.getAllByRole("button", { name: /^Remove the handover to / })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: /^Remove the handover to / }));
    expect(saved.calls).toEqual([
      { id: "a-1", handover_agent_ids: ["a-3", "a-4"] },
      { id: "a-1", handover_agent_ids: ["a-4"] },
    ]);
  });

  it("drops its removals once the agent refetches, so a handover re-added later is kept", () => {
    saved.calls = [];
    const listed = (ids: string[]) => ({
      id: "a-1",
      handover_agent_ids: ids,
      deprecated_handovers: ids
        .filter((id) => id !== "a-4")
        .map((id) => ({ id, name: id === "a-2" ? "Triage" : "Intel", reason: "deprecated" as const })),
    });
    const view = (agent: ReturnType<typeof listed>) => (
      <MemoryRouter>
        <DeprecatedHandoversNotice agent={agent} canManage />
      </MemoryRouter>
    );
    const { rerender } = renderWithProviders(view(listed(["a-2", "a-3", "a-4"])));
    fireEvent.click(screen.getAllByRole("button", { name: /^Remove the handover to / })[0]);
    // The refetch, then Triage re-added on the Config tab: a new list.
    rerender(view(listed(["a-3", "a-4", "a-2"])));
    expect(screen.getAllByRole("button", { name: /^Remove the handover to / })).toHaveLength(2);
    // Remove Intel (listed first): the re-added Triage stays in the save.
    fireEvent.click(screen.getAllByRole("button", { name: /^Remove the handover to / })[0]);
    expect(saved.calls[1]).toEqual({ id: "a-1", handover_agent_ids: ["a-4", "a-2"] });
  });
});

describe("RunProfileDeprecatedHandoversNotice", () => {
  it("names the profile the runs act as, whoever views the page", () => {
    render(<RunProfileDeprecatedHandoversNotice data={{ profile_id: "u-1", profile_name: "Alice", count: 2 }} />);
    expect(screen.getByTestId("run-profile-deprecated-handovers-notice").textContent).toContain(
      "2 of this agent's handovers are inactive for its runs: Alice, the profile they run as, cannot access their targets.",
    );
    // A manual run acts as whoever starts it: the notice says so.
    expect(screen.getByTestId("run-profile-deprecated-handovers-notice").textContent).toContain(
      "A run started by hand acts as whoever starts it.",
    );
  });

  it("renders nothing when the runs reach every handover", () => {
    render(<RunProfileDeprecatedHandoversNotice data={{ profile_id: "u-1", profile_name: "Alice", count: 0 }} />);
    expect(screen.queryByTestId("run-profile-deprecated-handovers-notice")).toBeNull();
  });

  it("names the flow owner on a flow, the profile its scheduled and event runs act as", () => {
    render(<RunProfileDeprecatedHandoversNotice data={{ profile_id: "u-1", profile_name: "Alice", count: 1 }} flow />);
    expect(screen.getByTestId("run-profile-deprecated-handovers-notice").textContent).toContain(
      "inactive for this flow's scheduled and event runs: Alice, the flow owner they run as",
    );
  });
});
