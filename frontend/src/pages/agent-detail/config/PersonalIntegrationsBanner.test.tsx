import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import type { Integration } from "@/types";
import { PersonalIntegrationsBanner } from "./PersonalIntegrationsBanner";
import { unsharedPersonalIntegrations, withheldAmong } from "./personal-integrations";

const OWNER = "owner-1";
const GROUP = "group-1";

function integration(id: string, overrides: Partial<Integration> = {}): Integration {
  return {
    id,
    user_id: OWNER,
    owner_name: "Owner",
    provider: "custom_openapi",
    name: `Integration ${id}`,
    is_company_managed: false,
    shared_group_ids: null,
    ...overrides,
  } as Integration;
}

const bound = { custom_openapi: ["i-1", "i-2"] };
const integrations = [integration("i-1"), integration("i-2")];

function agent(withholding: { integration_ids: string[]; set_by: string | null; set_at: string } | null = null) {
  return { user_id: OWNER, owner_name: "Owner", integration_bindings: bound, integration_withholding: withholding };
}

const withholding = (ids: string[]) => ({ integration_ids: ids, set_by: OWNER, set_at: "2026-11-05T10:00:00Z" });

describe("unsharedPersonalIntegrations", () => {
  it("keeps the bound personal integrations shared with none of the agent's groups", () => {
    const list = [
      integration("i-1"),
      integration("i-2", { shared_group_ids: [GROUP] }),
      integration("i-3", { is_company_managed: true }),
      integration("i-4"),
    ];
    const ids = unsharedPersonalIntegrations({ p: ["i-1", "i-2", "i-3"] }, list, [GROUP]).map((i) => i.id);
    expect(ids).toEqual(["i-1"]);
  });

  it("keeps the ones the people an agent is shared with, without any group, do not have", () => {
    const list = [integration("i-1"), integration("i-2", { shared_user_ids: ["user-2"] })];
    const ids = unsharedPersonalIntegrations({ p: ["i-1", "i-2"] }, list, null, ["user-2"]).map((i) => i.id);
    expect(ids).toEqual(["i-1"]);
  });

  it("keeps a row only some of the agent's groups and people hold", () => {
    const list = [
      integration("i-1", { shared_user_ids: ["alice"] }),
      integration("i-2", { shared_group_ids: [GROUP] }),
      integration("i-3", { shared_group_ids: [GROUP], shared_user_ids: ["alice", "bob"] }),
    ];
    const ids = unsharedPersonalIntegrations({ p: ["i-1", "i-2", "i-3"] }, list, [GROUP], ["alice", "bob"]).map(
      (i) => i.id,
    );
    expect(ids).toEqual(["i-1", "i-2"]);
  });

  it("is empty on an agent shared with nobody", () => {
    expect(unsharedPersonalIntegrations(bound, integrations, [], null)).toEqual([]);
  });
});

describe("withheldAmong", () => {
  it("keeps the withheld ids among the integrations listed", () => {
    expect([...withheldAmong(withholding(["i-1", "gone"]), ["i-1", "i-2"])]).toEqual(["i-1"]);
    expect(withheldAmong(null, ["i-1"]).size).toBe(0);
  });
});

describe("PersonalIntegrationsBanner", () => {
  it("lists every personal integration as lent by default", () => {
    renderWithProviders(
      <PersonalIntegrationsBanner agent={agent()} integrations={integrations} sharedGroupIds={[GROUP]} currentUserId={OWNER} onWithhold={vi.fn()} />,
    );
    expect(screen.getByText("Lent to the people this agent is shared with")).toBeTruthy();
    const switches = screen.getAllByRole("switch");
    expect(switches).toHaveLength(2);
    for (const sw of switches) expect(sw.getAttribute("aria-checked")).toBe("true");
  });

  it("withholds one integration when its switch is turned off", () => {
    const onWithhold = vi.fn();
    renderWithProviders(
      <PersonalIntegrationsBanner agent={agent()} integrations={integrations} sharedGroupIds={[GROUP]} currentUserId={OWNER} onWithhold={onWithhold} />,
    );
    fireEvent.click(screen.getByRole("switch", { name: "Lend Integration i-2 through this agent" }));
    expect(onWithhold).toHaveBeenCalledWith(["i-2"]);
  });

  it("lets the owner lend a withheld integration again", () => {
    const onWithhold = vi.fn();
    renderWithProviders(
      <PersonalIntegrationsBanner
        agent={agent(withholding(["i-1", "i-2"]))}
        integrations={integrations}
        sharedGroupIds={[GROUP]}
        currentUserId={OWNER}
        onWithhold={onWithhold}
      />,
    );
    fireEvent.click(screen.getByRole("switch", { name: "Lend Integration i-1 through this agent" }));
    expect(onWithhold).toHaveBeenCalledWith(["i-2"]);
  });

  it("lets an editor withhold but not lend again", () => {
    const fromAgent = [
      { id: "i-1", name: "Integration i-1", provider: "custom_openapi" },
      { id: "i-2", name: "Integration i-2", provider: "custom_openapi" },
    ];
    const onWithhold = vi.fn();
    renderWithProviders(
      <PersonalIntegrationsBanner
        agent={{ ...agent(withholding(["i-1"])), shared_personal_integrations: fromAgent }}
        integrations={[]}
        sharedGroupIds={[GROUP]}
        currentUserId="editor-2"
        onWithhold={onWithhold}
      />,
    );
    expect(screen.getByText(/only Owner can lend it again/)).toBeTruthy();
    const withheld = screen.getByRole("switch", { name: "Lend Integration i-1 through this agent" });
    expect(withheld.hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByRole("switch", { name: "Lend Integration i-2 through this agent" }));
    expect(onWithhold).toHaveBeenCalledWith(["i-1", "i-2"]);
  });

  it("lists an agent shared with people only", () => {
    renderWithProviders(
      <PersonalIntegrationsBanner
        agent={agent()}
        integrations={integrations}
        sharedGroupIds={null}
        sharedUserIds={["user-2"]}
        currentUserId={OWNER}
      />,
    );
    expect(screen.getAllByTestId("personal-integration-row")).toHaveLength(2);
  });

  it("renders nothing without a personal integration to explain", () => {
    const { container } = renderWithProviders(
      <PersonalIntegrationsBanner agent={agent()} integrations={integrations} sharedGroupIds={null} currentUserId={OWNER} />,
    );
    expect(container.textContent).toBe("");
  });
});
