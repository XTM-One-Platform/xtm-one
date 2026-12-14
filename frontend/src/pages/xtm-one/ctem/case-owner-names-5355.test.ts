// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import { auditChange, type AuditRow } from "@/lib/ctem-case-audit";
import { actorHref, ownerHref } from "./CaseEventDialog";
import { ownerRouteLine } from "./case-owner-why";
import { byCaseActivity, type CaseAutomation } from "./case-workers";

const T = (key: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((s, [k, v]) => s.replace(`{${k}}`, String(v)), key);

const PERSON = "7a1b2c3d-0000-4000-8000-000000000002";
const TEAM = "7a1b2c3d-0000-4000-8000-000000000001";
const AGENT = "7a1b2c3d-0000-4000-8000-0000000000aa";

function automation(id: string, agentId: string, enabled = true): CaseAutomation {
  return { id, name: id, enabled, agentId, agentName: id, fleetId: null, fleetName: null };
}

function eventRow(event: Partial<CtemCaseEvent>, actorType: "person" | "agent" | "system"): AuditRow {
  return { kind: "event", key: "k", at: null, phase: "scoping", autonomy: "autonomous", actorType, event: event as CtemCaseEvent } as AuditRow;
}

describe("#5355 owner says why in one line", () => {
  it("names the routing version and the fallback", () => {
    expect(ownerRouteLine({ version: 7, fallback: true, set_by: null }, T, () => null)).toBe("Routed by the case routing (version 7), as a fallback");
    expect(ownerRouteLine({ version: 7, fallback: false, set_by: null }, T, () => null)).toBe("Routed by the case routing (version 7)");
    expect(ownerRouteLine({ version: null, fallback: true, set_by: null }, T, () => null)).toBe("Routed by the case routing, as a fallback");
  });
  it("names the person who set it", () => {
    expect(ownerRouteLine({ version: null, fallback: false, set_by: PERSON }, T, (id) => (id === PERSON ? "Ada" : null))).toBe("Set by Ada");
    expect(ownerRouteLine(null, T, () => null)).toBeNull();
  });
});

describe("#5355 history names owners and actors with links", () => {
  it("reads the owner names the server served, a team included", () => {
    const change = auditChange(
      { kind: "owner", from: PERSON, to: `group:${TEAM}`, from_name: "Ada", to_name: "Infra" },
      { word: () => null, person: () => "fallback", team: () => "team fallback", date: (d) => d },
    );
    expect(change).toEqual({ from: "Ada", to: "Infra" });
  });
  it("falls back to the page's own lookup when the server named no owner", () => {
    const change = auditChange(
      { kind: "owner", from: PERSON, to: `group:${TEAM}`, from_name: null, to_name: null },
      { word: () => null, person: () => "Ada", team: () => "Infra", date: (d) => d },
    );
    expect(change).toEqual({ from: "Ada", to: "Infra" });
  });
  it("links an owner for an administrator only", () => {
    expect(ownerHref(`group:${TEAM}`, true)).toBe(`/users-and-groups/groups/${TEAM}`);
    expect(ownerHref(PERSON, true)).toBe(`/users-and-groups/users/${PERSON}`);
    expect(ownerHref(PERSON, false)).toBeNull();
  });
  it("links a named agent and never an agent the viewer cannot see", () => {
    expect(actorHref(eventRow({ actor: AGENT, actor_name: "Loop Orchestrator" }, "agent"), false)).toBe(`/agents/${AGENT}`);
    expect(actorHref(eventRow({ actor: AGENT, actor_name: null }, "agent"), true)).toBeNull();
    expect(actorHref(eventRow({ actor: "system" }, "system"), true)).toBeNull();
  });
});

describe("#5355 worked by lists the most active agents first", () => {
  it("puts the agent with the most writes first, enabled automations ahead", () => {
    const list = [automation("loop", "a-loop"), automation("analyst", "a-analyst"), automation("off", "a-off", false)];
    const ordered = byCaseActivity(list, [{ agent_id: "a-off" }, { agent_id: "a-analyst" }, { agent_id: "a-loop" }]);
    expect(ordered.map((a) => a.id)).toEqual(["analyst", "loop", "off"]);
  });
  it("keeps the order without a worker read", () => {
    const list = [automation("b", "x"), automation("a", "y")];
    expect(byCaseActivity(list, undefined)).toBe(list);
  });
});
