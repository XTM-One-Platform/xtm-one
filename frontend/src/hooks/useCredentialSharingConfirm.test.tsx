import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import type { ResourcePreviewItem } from "@/types";
import { useCredentialSharingConfirm } from "./useCredentialSharingConfirm";

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", () => ({ api }));

const audience = {
  everyone: false,
  people_count: 0,
  people: [],
  groups: [],
  public_link: false,
  anonymous_channels: [],
  mcp_key_holders: false,
  a2a_partners: false,
  webhook_callers: false,
};

/** Alice's GitHub, lent through the agent being shared, which would also orphan another agent. */
const item = {
  resource: { kind: "integration", id: "gh-1", name: "GitHub", provider: "github" },
  secret: { kind: "api_key", scopes: [], is_company: false, holder_id: "u-a", holder_name: "Alice" },
  via: { type: "agent", id: "agent-1", name: "Triage bot" },
  gained: { ...audience, people_count: 1, people: [{ name: "Bob" }] },
  lost: audience,
  notes: [],
  opt_outs: ["withhold_through_agent"],
  orphaned_agents: [{ type: "agent", id: "agent-2", name: "Other", visible: true, is_company_managed: false, owner_name: "Carol" }],
} as unknown as ResourcePreviewItem;

let answer: Promise<boolean> | null = null;

function Harness() {
  const [element, confirm] = useCredentialSharingConfirm();
  return (
    <>
      {element}
      <button type="button" onClick={() => (answer = confirm({ entity_type: "agent", entity_id: "agent-1" } as never))}>
        Share
      </button>
    </>
  );
}

describe("useCredentialSharingConfirm", () => {
  beforeEach(() => {
    answer = null;
    api.get.mockReset();
    api.put.mockReset();
    api.post.mockReset().mockResolvedValue({ items: [item], requires_confirmation: true, truncated: false });
  });

  async function confirmWithholding() {
    renderWithProviders(<Harness />);
    fireEvent.click(screen.getByText("Share"));
    await screen.findByTestId("credential-sharing-dialog");
    fireEvent.click(screen.getByLabelText("Don't lend it through this agent"));
    await act(async () => {
      fireEvent.click(screen.getByTestId("credential-sharing-confirm"));
    });
  }

  it("does not share, nor unbind what it would orphan, when a withhold fails", async () => {
    api.get.mockResolvedValue({ id: "agent-1", integration_withholding: null });
    api.put.mockRejectedValue(new Error("403"));

    await confirmWithholding();

    await waitFor(async () => expect(await answer).toBe(false));
    // The one PUT is the withhold; no orphaned agent was unbound.
    expect(api.put).toHaveBeenCalledTimes(1);
    expect(api.put).toHaveBeenCalledWith("/agents/agent-1", { withheld_integration_ids: ["gh-1"] });
  });

  it("withholds first, then unbinds the orphans, then shares", async () => {
    api.get.mockImplementation(async (path: string) =>
      path === "/agents/agent-1"
        ? { id: "agent-1", integration_withholding: { integration_ids: ["old"], set_by: null, set_at: "" } }
        : { id: "agent-2", integration_bindings: { github: ["gh-1"] } },
    );
    api.put.mockResolvedValue({});

    await confirmWithholding();

    await waitFor(async () => expect(await answer).toBe(true));
    expect(api.put.mock.calls.map((call) => call[0])).toEqual(["/agents/agent-1", "/agents/agent-2"]);
    expect(api.put.mock.calls[0][1]).toEqual({ withheld_integration_ids: ["old", "gh-1"] });
  });
});
