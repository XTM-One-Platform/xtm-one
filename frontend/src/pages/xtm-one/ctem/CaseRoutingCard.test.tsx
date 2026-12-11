// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseRouting } from "@/hooks/api/useCtemCasesApi";
import { CaseRoutingCard, ROUTING_STEPS } from "./CaseRoutingCard";

const state = vi.hoisted(() => ({
  stored: "" as string,
  routing: undefined as CtemCaseRouting | undefined,
  saved: [] as unknown[],
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true }) }));
vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useCtemCaseRouting: () => ({ data: state.routing, isError: false }),
}));
vi.mock("@/hooks/api/useGroupApi", () => ({ useGroups: () => ({ data: [{ id: "g1", name: "SOC team", member_count: 2 }] }) }));
vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useUserDirectory: () => ({ data: [] }),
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
    expect(screen.getByTestId("ctem-case-routing.default-owner-value").textContent).toBe("SOC team");
    fireEvent.click(screen.getByTestId("ctem-case-routing.edit"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(state.saved).toEqual([]);
    expect(screen.getByTestId("ctem-case-routing.default-owner-value").textContent).toBe("SOC team");
  });
});
