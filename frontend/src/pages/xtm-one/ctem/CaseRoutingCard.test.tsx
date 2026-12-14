// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseRouting } from "@/hooks/api/useCtemCasesApi";
import { CaseRoutingCard, ROUTING_STEPS, resolveOwner } from "./CaseRoutingCard";

const state = vi.hoisted(() => ({
  stored: "" as string,
  routing: undefined as CtemCaseRouting | undefined,
  saved: [] as unknown[],
  directoryPending: false,
  isAdmin: true,
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: state.isAdmin }) }));
vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useCtemCaseRouting: () => ({ data: state.routing, isError: false }),
}));
vi.mock("@/hooks/api/useGroupApi", () => ({ useGroups: () => ({ data: [{ id: "g1", name: "SOC team", member_count: 2 }] }) }));
vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useUserDirectory: (q: string) =>
    q && state.directoryPending
      ? { data: undefined, isLoading: true }
      : { data: q ? [{ id: "u1", email: "lab-analytics-01@filigran.io", full_name: "Lab analytics user 01" }] : [], isLoading: false },
}));
vi.mock("@/hooks/api/useOrganizationContextApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationContextApi")>()),
  useOrganizationContext: () => ({ data: { version: 7, profile: { name: "Acme", primary_assets: [], case_default_owner: state.stored } } }),
  usePatchOrganizationContext: () => ({ isPending: false, mutate: (body: unknown) => state.saved.push(body) }),
}));

const routing = (over: Partial<CtemCaseRouting> = {}): CtemCaseRouting => ({
  default_owner: "",
  seed: "",
  decide_groups: ["Deciders"],
  open: 9,
  counts: { asset_group: 4, primary_asset: 1, default: 0, decider: 2, person: 1, other: 1 },
  ...over,
});

describe("case owner routing card (#4963)", () => {
  it("shows the routing to a reader read-only: the steps and the owner, no Edit (#5131)", () => {
    state.isAdmin = false;
    state.routing = routing();
    state.stored = "lab-analytics-01@filigran.io";
    try {
      renderWithProviders(<CaseRoutingCard />);
      expect(screen.getByTestId("ctem-case-routing.steps")).toBeTruthy();
      expect(screen.getByTestId("ctem-case-routing.default-owner-name").textContent).toBe("Lab analytics user 01");
      expect(screen.queryByTestId("ctem-case-routing.edit")).toBeNull();
    } finally {
      state.isAdmin = true;
      state.stored = "";
    }
  });

  it("lists the four routing steps in order with the open cases each routed", () => {
    state.routing = routing();
    renderWithProviders(<CaseRoutingCard />);
    const steps = screen.getByTestId("ctem-case-routing.steps");
    const items = [...steps.querySelectorAll("li")].map((li) => li.getAttribute("data-testid"));
    expect(items).toEqual(ROUTING_STEPS.map((s) => `ctem-case-routing.step-${s}`));
    expect(items).toEqual(["ctem-case-routing.step-asset_group", "ctem-case-routing.step-primary_asset", "ctem-case-routing.step-default", "ctem-case-routing.step-decider"]);
    expect(screen.getByTestId("ctem-case-routing.count-asset_group").textContent).toBe("4 open cases");
    expect(screen.getByTestId("ctem-case-routing.count-primary_asset").textContent).toBe("1 open case");
    expect(screen.getByTestId("ctem-case-routing.count-default").textContent).toBe("no open case");
    expect(screen.getByTestId("ctem-case-routing.step-decider").textContent).toContain("The group Deciders, as a team");
    // UX r1 B4: one catalog phrase with two plural arguments.
    expect(screen.getByTestId("ctem-case-routing.rest").textContent).toBe("1 open case was assigned by a person. 1 open case has no routed owner.");
  });

  it("carries the section anchor and an icon like its sibling cards (UX r1 B2)", () => {
    state.routing = routing();
    renderWithProviders(<CaseRoutingCard id="org-case_routing" />);
    const card = document.getElementById("org-case_routing");
    expect(card?.getAttribute("data-anchor")).toBe("card");
    expect(card?.getAttribute("tabindex")).toBe("-1");
  });

  it("shows a saved person by name with the email as the secondary line (UX r1 B1)", () => {
    state.routing = routing();
    state.stored = "lab-analytics-01@filigran.io";
    renderWithProviders(<CaseRoutingCard />);
    expect(screen.getByTestId("ctem-case-routing.default-owner-name").textContent).toBe("Lab analytics user 01");
    expect(screen.getByTestId("ctem-case-routing.default-owner-value").textContent).toContain("lab-analytics-01@filigran.io");
  });

  it("keeps the saved person's name in the picker field when editing (UX r2 B5)", () => {
    state.routing = routing();
    state.stored = "lab-analytics-01@filigran.io";
    state.directoryPending = false;
    renderWithProviders(<CaseRoutingCard />);
    fireEvent.click(screen.getByTestId("ctem-case-routing.edit"));
    expect((screen.getByRole("combobox") as HTMLInputElement).value).toBe("Lab analytics user 01");
  });

  it("never reads a pending directory lookup as no match (UX r2 B6)", () => {
    state.routing = routing();
    state.stored = "lab-analytics-01@filigran.io";
    state.directoryPending = true;
    renderWithProviders(<CaseRoutingCard />);
    const value = screen.getByTestId("ctem-case-routing.default-owner-value");
    expect(value.textContent).not.toContain("No team or account has this name");
    expect(screen.getByTestId("ctem-case-routing.default-owner-pending")).toBeTruthy();
    state.directoryPending = false;
  });

  it("resolves a team, a person and a value naming neither", () => {
    const groups = [{ name: "SOC team", member_count: 2 }];
    const people = [{ email: "a@x.io", full_name: "Ann" }];
    expect(resolveOwner("soc TEAM", groups, people)).toEqual({ kind: "team", name: "SOC team", members: 2 });
    expect(resolveOwner("A@x.io", groups, people)).toEqual({ kind: "person", name: "Ann", email: "a@x.io" });
    expect(resolveOwner(" gone ", groups, people)).toEqual({ kind: "unresolved", value: "gone" });
  });

  it("names the deployment variable while the setting was never saved", () => {
    state.routing = routing({ seed: "soc@example.com" });
    state.stored = "";
    renderWithProviders(<CaseRoutingCard />);
    const value = screen.getByTestId("ctem-case-routing.default-owner-value");
    expect(value.textContent).toContain("soc@example.com");
    expect(value.textContent).toContain("CTEM_CASE_DEFAULT_OWNER");
  });

  it("shows the saved team and writes nothing on a cancelled edit", () => {
    state.routing = routing();
    state.stored = "SOC team";
    state.saved = [];
    renderWithProviders(<CaseRoutingCard />);
    expect(screen.getByTestId("ctem-case-routing.default-owner-name").textContent).toBe("SOC team");
    expect(screen.getByTestId("ctem-case-routing.default-owner-value").textContent).toContain("Team, 2 members");
    fireEvent.click(screen.getByTestId("ctem-case-routing.edit"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(state.saved).toEqual([]);
    expect(screen.getByTestId("ctem-case-routing.default-owner-name").textContent).toBe("SOC team");
  });
});
