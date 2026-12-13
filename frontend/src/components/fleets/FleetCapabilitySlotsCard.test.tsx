// The capabilities card (#1201): one row per capability type, a row expands
// to its members (Custom and Reset to fleet choice), a type change asks before
// it replaces a custom member's choice. Inside the setup wizard (#1151, UX r1
// B2 and A1, r2 B4) nothing leaves the wizard in the same tab; on the Members
// view a member links to its agent and the card can be collapsed.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import type { Fleet, FleetCapabilityType } from "@/hooks/api/useFleetApi";
import { renderWithProviders } from "@/testing/providers";

import { FleetCapabilitySlotsCard } from "./FleetCapabilitySlotsCard";

const api = vi.hoisted(() => ({
  refetch: vi.fn(),
  setType: vi.fn(),
  setMember: vi.fn(),
  types: [] as unknown[],
}));

vi.mock("@/hooks/api/useFleetApi", () => ({
  useFleetCapabilitySlots: () => ({
    data: { fleet_id: "f1", members: [], types: api.types },
    isLoading: false,
    error: null,
    refetch: api.refetch,
  }),
  useSetFleetCapability: () => ({ mutate: api.setType, isPending: false }),
  useSetFleetMemberSlot: () => ({ mutate: api.setMember, isPending: false }),
}));

const JIRA = { integration_id: "i1", provider: "jira", name: "Jira ITS" };
const SNOW = { integration_id: "i2", provider: "servicenow", name: "ServiceNow" };

const TICKETING_NONE: FleetCapabilityType = {
  capability: "ticketing",
  label: "Ticketing",
  state: "none_connected",
  choice: [],
  candidates: [],
  builtin: null,
  members: [{ member_id: "m1", agent_id: "a1", name: "Vuln Triage Analyst", role_label: "Triage", can_edit: true, bound: [], custom: false }],
};

const TICKETING_CUSTOM: FleetCapabilityType = {
  capability: "ticketing",
  label: "Ticketing",
  state: "connected",
  choice: [JIRA],
  candidates: [JIRA, SNOW],
  builtin: null,
  members: [
    { member_id: "m1", agent_id: "a1", name: "Mobilizer", role_label: "Mobilization", can_edit: true, bound: [JIRA], custom: false },
    { member_id: "m2", agent_id: "a2", name: "Validator", role_label: "Validation", can_edit: true, bound: [SNOW], custom: true },
  ],
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  api.refetch.mockClear();
  api.setType.mockReset();
  api.setMember.mockClear();
});

const fleet = { id: "f1", name: "Vulnerability management", is_builtin: true } as unknown as Fleet;
const render = (inSetup: boolean) =>
  renderWithProviders(
    <MemoryRouter>
      <FleetCapabilitySlotsCard fleet={fleet} inSetup={inSetup} />
    </MemoryRouter>,
  );

describe("FleetCapabilitySlotsCard", () => {
  it("draws one row per capability type with its member count", () => {
    api.types = [TICKETING_CUSTOM];
    render(false);
    expect(screen.getAllByTestId("fleet-capability-slot-row")).toHaveLength(1);
    expect(screen.getByText("2 members")).toBeInTheDocument();
    expect(screen.getByText("Custom")).toBeInTheDocument();
  });

  it("in the setup wizard: no link out, no collapse, Connect one opens a new tab and refetches on return", () => {
    api.types = [TICKETING_NONE];
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    render(true);
    expect(screen.getByText("1 member")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hide Capabilities" })).toBeNull();
    fireEvent.click(screen.getByText("Ticketing"));
    expect(screen.getByText("Vuln Triage Analyst")).toBeInTheDocument();
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Connect one" }));
    expect(opened).toHaveBeenCalledWith("/integrations", "_blank", "noopener,noreferrer");
    window.dispatchEvent(new Event("focus"));
    expect(api.refetch).toHaveBeenCalledTimes(1);
  });

  it("on the Members view: a member links to its agent in the same tab and the card can be collapsed", () => {
    api.types = [TICKETING_NONE];
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    render(false);
    fireEvent.click(screen.getByText("Ticketing"));
    const link = screen.getByRole("link", { name: "Vuln Triage Analyst" });
    expect(link).toHaveAttribute("href", "/agents/a1");
    expect(link).not.toHaveAttribute("target");
    fireEvent.click(screen.getByRole("button", { name: "Connect one" }));
    expect(opened).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Hide Capabilities" })).toHaveAttribute("aria-expanded", "true");
  });

  it("a Not usable row names its first blocked integration in one line, the rest behind +N (UX r2 B4 of #1376)", () => {
    api.types = [
      {
        ...TICKETING_NONE,
        state: "not_usable",
        blocked: [
          { ...JIRA, reason: "not_company_managed" },
          { ...SNOW, reason: "not_connected" },
          { integration_id: "i3", provider: "youtrack", name: "YouTrack", reason: "not_company_managed" },
        ],
      },
    ];
    render(false);
    const cell = screen.getByTestId("type-blocked-chip-ticketing");
    expect(screen.getAllByTestId("type-blocked-chip-ticketing")).toHaveLength(1);
    expect(within(cell).getByText("Jira ITS · Not company-managed")).toBeInTheDocument();
    expect(within(cell).queryByText("ServiceNow · Sign-in not finished")).toBeNull();
    const more = screen.getByTestId("type-blocked-chip-more-ticketing");
    expect(more).toHaveTextContent("+2");
    expect(more).toHaveAttribute("aria-label", "ServiceNow · Sign-in not finished\nYouTrack · Not company-managed");
  });

  it("a ticketing row with no target reads Not configured and links to the Response tab, never a picker (#5153)", () => {
    api.types = [{ ...TICKETING_NONE, candidates: [JIRA], managed_by: "ticketing_targets" }];
    render(false);
    expect(screen.getByTestId("type-not-configured-ticketing")).toHaveTextContent("Not configured");
    expect(screen.queryByText("None connected")).toBeNull();
    const link = screen.getByRole("link", { name: "Set in CTEM settings > Response > Ticketing targets" });
    expect(link.getAttribute("href")).toContain("card=ticketing_targets");
    // The label sits in a wrapper span, never as the link's direct child: the Button styles its
    // direct spans as flex boxes, which drop the ellipsis (#5247 UX round 2).
    const label = screen.getByTestId("type-managed-label-ticketing");
    expect(label.parentElement).toBe(link);
    expect(label).toHaveTextContent("Set in CTEM settings > Response > Ticketing targets");
    expect(label.firstElementChild).not.toBeNull();
    expect(label.firstElementChild).toHaveTextContent("Set in CTEM settings > Response > Ticketing targets");
    expect(screen.queryByRole("combobox", { name: "Fleet choice for Ticketing" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect one" })).toBeNull();
    fireEvent.click(screen.getByText("Ticketing"));
    expect(screen.queryByRole("combobox", { name: "Ticketing for Vuln Triage Analyst" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reset to fleet choice" })).toBeNull();
  });

  it("resets a custom member to the fleet choice", () => {
    api.types = [TICKETING_CUSTOM];
    render(false);
    fireEvent.click(screen.getByText("Ticketing"));
    const rows = screen.getAllByTestId("fleet-capability-member-row");
    expect(within(rows[0]).queryByRole("button", { name: "Reset to fleet choice" })).toBeNull();
    fireEvent.click(within(rows[1]).getByRole("button", { name: "Reset to fleet choice" }));
    expect(api.setMember).toHaveBeenCalledWith({ memberId: "m2", capability: "ticketing", integrationIds: ["i1"] }, expect.anything());
  });

  it("asks before a type change replaces a custom member's choice, and keeps it on Keep their choice", async () => {
    api.types = [{ ...TICKETING_CUSTOM, candidates: [JIRA, SNOW] }];
    render(false);
    // The fleet choice picker of the row (a multi-select, #2424): add ServiceNow next to Jira.
    fireEvent.click(screen.getByRole("combobox", { name: "Fleet choice for Ticketing" }));
    fireEvent.click(await screen.findByRole("option", { name: "ServiceNow" }));
    expect(await screen.findByText("Replace the custom choices?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep their choice" }));
    await waitFor(() =>
      expect(api.setType).toHaveBeenCalledWith(
        { capability: "ticketing", integrationIds: ["i1", "i2"], overrideCustom: false },
        expect.anything(),
      ),
    );
  });

  it("binds a second integration on a non-notification capability and unbinds one of two alone (#2424)", async () => {
    const both = { ...TICKETING_CUSTOM, choice: [JIRA, SNOW], members: [{ ...TICKETING_CUSTOM.members[0], bound: [JIRA, SNOW] }] };
    api.types = [{ ...both, capability: "edr_xdr", label: "EDR / XDR" }];
    render(false);
    // Both bound integrations read as chips of the type row.
    expect(screen.getAllByTestId("type-bound-edr_xdr")).toHaveLength(2);
    fireEvent.click(screen.getByRole("combobox", { name: "Fleet choice for EDR / XDR" }));
    fireEvent.click(await screen.findByRole("option", { name: "Jira ITS" }));
    await waitFor(() =>
      expect(api.setType).toHaveBeenCalledWith({ capability: "edr_xdr", integrationIds: ["i2"], overrideCustom: false }, expect.anything()),
    );
  });

  it("one integration picked on three capabilities in a row reads bound on all three (#3241)", async () => {
    // A binding is stored per provider on the agent, as PUT /fleets/{id}/capabilities/{capability}
    // writes it: Defender XDR bound for EDR / XDR also serves SIEM and Vulnerability scanner.
    const DEFENDER = { integration_id: "d1", provider: "microsoft_defender", name: "Microsoft Defender XDR" };
    const roles: Record<string, string[]> = { m1: ["edr_xdr", "siem"], m2: ["edr_xdr", "scanner"] };
    const held = new Set<string>();
    const labels: Record<string, string> = { edr_xdr: "EDR / XDR", siem: "SIEM", scanner: "Vulnerability scanner" };
    const typesNow = (): FleetCapabilityType[] =>
      Object.keys(labels).map((capability) => {
        const members = Object.keys(roles)
          .filter((id) => roles[id].includes(capability))
          .map((id) => ({ member_id: id, agent_id: `a${id}`, name: id, role_label: "", can_edit: true, bound: held.has(id) ? [DEFENDER] : [], custom: false }));
        const filled = members.filter((member) => member.bound.length > 0).length;
        return {
          capability,
          label: labels[capability],
          state: filled === members.length ? "connected" : filled ? "partial" : "not_bound",
          choice: filled ? [DEFENDER] : [],
          candidates: [DEFENDER],
          builtin: null,
          members,
        };
      });
    api.setType.mockImplementation(({ capability, integrationIds }: { capability: string; integrationIds: string[] }) => {
      for (const id of Object.keys(roles).filter((member) => roles[member].includes(capability))) {
        if (integrationIds.includes("d1")) held.add(id);
        else held.delete(id);
      }
      api.types = typesNow();
    });
    api.types = typesNow();
    const { rerender } = render(true);
    const ui = (
      <MemoryRouter>
        <FleetCapabilitySlotsCard fleet={fleet} inSetup />
      </MemoryRouter>
    );
    for (const label of ["EDR / XDR", "SIEM", "Vulnerability scanner"]) {
      fireEvent.click(screen.getByRole("combobox", { name: `Fleet choice for ${label}` }));
      fireEvent.click(await screen.findByRole("option", { name: "Microsoft Defender XDR" }));
      // Already bound through the first pick: the click would unbind it everywhere, so it asks.
      const keep = screen.queryByRole("button", { name: "Keep it" });
      if (keep) fireEvent.click(keep);
      await waitFor(() => expect(screen.queryByRole("button", { name: "Keep it" })).toBeNull());
      rerender(ui);
    }
    expect(api.setType).toHaveBeenCalledTimes(1);
    for (const capability of ["edr_xdr", "siem", "scanner"]) {
      expect(screen.getAllByTestId(`type-bound-${capability}`)).toHaveLength(1);
    }
    expect(screen.getAllByText("Connected")).toHaveLength(3);
    expect(screen.queryByText("Not bound")).toBeNull();
  });

  it("removes a shared integration from the other capabilities only once the person confirms (#3241)", async () => {
    const DEFENDER = { integration_id: "d1", provider: "microsoft_defender", name: "Microsoft Defender XDR" };
    const member = { member_id: "m1", agent_id: "a1", name: "Mobilizer", role_label: "Mobilization", can_edit: true, bound: [DEFENDER], custom: false };
    const row = (capability: string, label: string): FleetCapabilityType => ({
      capability,
      label,
      state: "connected",
      choice: [DEFENDER],
      candidates: [DEFENDER],
      builtin: null,
      members: [member],
    });
    api.types = [row("edr_xdr", "EDR / XDR"), row("siem", "SIEM")];
    render(false);
    fireEvent.click(screen.getByRole("combobox", { name: "Fleet choice for SIEM" }));
    fireEvent.click(await screen.findByRole("option", { name: "Microsoft Defender XDR" }));
    expect(await screen.findByText("Remove Microsoft Defender XDR from EDR / XDR too?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove it everywhere" }));
    await waitFor(() =>
      expect(api.setType).toHaveBeenCalledWith({ capability: "siem", integrationIds: [], overrideCustom: false }, expect.anything()),
    );
  });

  it("lists the Mobilization member under EDR / XDR and SIEM, the slots it can apply a change through (#2061)", () => {
    const mobilizer = { member_id: "m1", agent_id: "a1", name: "Remediation Coordinator", role_label: "Mobilization", can_edit: true, bound: [], custom: false };
    api.types = [
      { ...TICKETING_NONE, capability: "edr_xdr", label: "EDR / XDR", members: [mobilizer] },
      { ...TICKETING_NONE, capability: "siem", label: "SIEM", members: [mobilizer] },
    ];
    render(false);
    expect(screen.getAllByTestId("fleet-capability-slot-row")).toHaveLength(2);
    for (const label of ["EDR / XDR", "SIEM"]) {
      fireEvent.click(screen.getByText(label));
    }
    expect(screen.getAllByRole("link", { name: "Remediation Coordinator" })).toHaveLength(2);
    expect(screen.getAllByText("Mobilization")).toHaveLength(2);
  });
});
