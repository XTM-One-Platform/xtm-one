/**
 * Who a "with your assistant" hand-off opens the chat on - `yarn test:unit`.
 *
 * The Video Studio opened every chat on the General Assistant, even for a user
 * whose default agent carries the Video Studio tool; the Presentations module
 * already opened on the default agent. Both read these two functions now.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import type { Agent } from "../types/index.ts";
import { agentsCarrying, carriesJob, firstToolAgent } from "./tool-agents.ts";

const TOOL = "video_studio";

function agent(id: string, overrides: Partial<Agent> = {}): Agent {
  return {
    id,
    name: id,
    enabled: true,
    disable_chat: false,
    is_company_managed: false,
    builtin_tool_ids: [TOOL],
    ...overrides,
  } as Agent;
}

test("only the enabled chat agents carrying the tool are offered, by name", () => {
  const agents = [
    agent("zed"),
    agent("alpha"),
    agent("no-tool", { builtin_tool_ids: ["generate_presentation"] }),
    agent("off", { enabled: false }),
    agent("api-only", { disable_chat: true }),
  ];
  assert.deepEqual(
    agentsCarrying(agents, TOOL).map((a) => a.id),
    ["alpha", "zed"],
  );
});

test("the user's default agent comes first when it carries the tool", () => {
  const offered = agentsCarrying([agent("mine"), agent("other")], TOOL);
  assert.equal(firstToolAgent(offered, "mine", true), "mine");
});

test("a default agent without the tool falls back on the General Assistant", () => {
  const offered = agentsCarrying([agent("mine", { builtin_tool_ids: [] }), agent("other")], TOOL);
  assert.equal(firstToolAgent(offered, "mine", true), null);
});

const FLEETS = { suite: "platform", fn: "create_fleet" };

test("a job of a group is carried through the group only, never a former id (#5257)", () => {
  assert.equal(carriesJob(["platform"], null, FLEETS), true);
  assert.equal(carriesJob(["fleets"], null, FLEETS), false);
  assert.equal(carriesJob(["agent_builder"], null, "platform"), false);
  assert.equal(carriesJob(["web"], null, FLEETS), false);
});

test("an allow list that drops the job's function does not carry it", () => {
  assert.equal(carriesJob(["platform"], { platform: ["list_agents"] }, FLEETS), false);
  assert.equal(carriesJob(["platform"], { platform: ["list_agents", "create_fleet"] }, FLEETS), true);
});

test("a job needing several functions is carried only by a list that keeps them all", () => {
  const workflow = { suite: "platform", fn: ["list_fleets", "create_fleet"] };
  assert.equal(carriesJob(["platform"], null, workflow), true);
  assert.equal(carriesJob(["platform"], { platform: ["create_fleet"] }, workflow), false);
  assert.equal(carriesJob(["platform"], { platform: ["list_fleets", "create_fleet"] }, workflow), true);
  assert.equal(carriesJob(["platform"], null, { suite: "platform", fn: [] }), true);
});

test("an agent migrated to the platform group is still offered for fleets", () => {
  const migrated = agent("migrated", { builtin_tool_ids: ["platform"] });
  const builderOnly = agent("builder", {
    builtin_tool_ids: ["platform"],
    builtin_allowed_tools: { platform: ["list_agents", "create_agent"] },
  });
  assert.deepEqual(
    agentsCarrying([migrated, builderOnly], FLEETS, ALIASES).map((a) => a.id),
    ["migrated"],
  );
});

test("without the General Assistant, a company-managed agent carrying the tool, else any", () => {
  const offered = agentsCarrying([agent("a"), agent("company", { is_company_managed: true })], TOOL);
  assert.equal(firstToolAgent(offered, null, false), "company");
  assert.equal(firstToolAgent(agentsCarrying([agent("a")], TOOL), null, false), "a");
  assert.equal(firstToolAgent([], null, false), null);
});
