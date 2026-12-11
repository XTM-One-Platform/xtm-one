// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import type { CtemCaseChatTarget } from "@/hooks/api/useCtemCasesApi";
import { CASE_CHAT_AI_OFF, CASE_CHAT_REASON, caseChatButton, caseChatPrompt } from "./case-chat";

const OWNER = { active: true, fleet_id: "f-1" };
const target = (over: Partial<CtemCaseChatTarget> = {}): CtemCaseChatTarget => ({
  available: true,
  reason: null,
  fleet_id: "f-1",
  fleet_name: "CTEM loop",
  agent_id: "a-1",
  agent_name: "Orchestrator",
  ...over,
});

describe("caseChatButton (#4629)", () => {
  it("is hidden when no active fleet runs the case", () => {
    expect(caseChatButton(null, target(), true).show).toBe(false);
    expect(caseChatButton({ active: false, fleet_id: "f-1" }, target(), true).show).toBe(false);
    expect(caseChatButton({ active: true, fleet_id: null }, target(), true).show).toBe(false);
  });

  it("is enabled when the reader can chat with the orchestrator, whatever the case waits for", () => {
    expect(caseChatButton(OWNER, target(), true)).toEqual({ show: true, enabled: true, reason: null });
  });

  it("is disabled while the target loads", () => {
    expect(caseChatButton(OWNER, undefined, true)).toEqual({ show: true, enabled: false, reason: null });
  });

  it("is disabled with the reason when the reader cannot chat with the orchestrator", () => {
    for (const reason of ["no_orchestrator", "agent_unavailable", "chat_disabled"] as const) {
      expect(caseChatButton(OWNER, target({ available: false, reason, agent_id: null }), true)).toEqual({
        show: true,
        enabled: false,
        reason: CASE_CHAT_REASON[reason],
      });
    }
  });

  it("is hidden when the server says no fleet owns the case", () => {
    expect(caseChatButton(OWNER, target({ available: false, reason: "no_owner" }), true).show).toBe(false);
  });

  it("is disabled with the reason when AI is off", () => {
    expect(caseChatButton(OWNER, target(), false)).toEqual({ show: true, enabled: false, reason: CASE_CHAT_AI_OFF });
  });
});

describe("caseChatPrompt (#4773)", () => {
  it("asks where the case stands, naming it by its title and never its id, through one catalog key", () => {
    const seen: { key: string; values?: Record<string, string> }[] = [];
    const t = (key: string, values?: Record<string, string>) => {
      seen.push({ key, values });
      return key.replace(/\{(\w+)\}/g, (_, name: string) => values?.[name] ?? "");
    };
    const prompt = caseChatPrompt(t, { title: "Patch the VPN" });
    expect(prompt).toBe(
      'Explain in plain words where the case "Patch the VPN" stands: what is done, what it waits for and what I can do now. Read the case first.',
    );
    expect(seen).toHaveLength(1);
    expect(seen[0].values).toEqual({ title: "Patch the VPN" });
  });
});
