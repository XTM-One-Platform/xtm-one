/**
 * A flow agent's settings on the General card - `yarn test:unit`.
 *
 * The draft is checked with the server's rules (`services/flow_agent.py`) so
 * Save is blocked on what the API would refuse, and it is written back into
 * `config.flow` without touching the agent's other config keys.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { configWithFlow, flowDraftErrors, flowDraftFromConfig, MAX_FLOW_TIMEOUT_SECONDS, MIN_FLOW_TIMEOUT_SECONDS } from "./flow-config.ts";

const FLOW_ID = "22222222-2222-2222-2222-222222222222";

test("a stored flow config reads into the draft", () => {
  const draft = flowDraftFromConfig({ flow: { flow_id: FLOW_ID, wait: false, timeout_seconds: 60 } });
  assert.deepEqual(draft, { flowId: FLOW_ID, wait: false, timeoutSeconds: "60" });
});

test("an agent with no flow config starts waiting with the default timeout", () => {
  assert.deepEqual(flowDraftFromConfig(null), { flowId: "", wait: true, timeoutSeconds: "900" });
  assert.deepEqual(flowDraftFromConfig({ flow: ["not", "an", "object"] }), { flowId: "", wait: true, timeoutSeconds: "900" });
});

test("a draft without a flow is refused", () => {
  assert.deepEqual(flowDraftErrors({ flowId: "", wait: true, timeoutSeconds: "900" }), [{ code: "flow" }]);
});

test("a waiting draft needs a whole timeout within the server's bounds", () => {
  const values = { min: MIN_FLOW_TIMEOUT_SECONDS, max: MAX_FLOW_TIMEOUT_SECONDS };
  for (const timeoutSeconds of ["", "9", "86401", "12.5", "abc"]) {
    assert.deepEqual(flowDraftErrors({ flowId: FLOW_ID, wait: true, timeoutSeconds }), [{ code: "timeout", values }], timeoutSeconds);
  }
  for (const timeoutSeconds of ["10", " 900 ", "86400"]) {
    assert.deepEqual(flowDraftErrors({ flowId: FLOW_ID, wait: true, timeoutSeconds }), [], timeoutSeconds);
  }
});

test("a draft that does not wait ignores the timeout", () => {
  assert.deepEqual(flowDraftErrors({ flowId: FLOW_ID, wait: false, timeoutSeconds: "" }), []);
});

test("the draft is written into config.flow, other keys kept", () => {
  const config = configWithFlow({ other: { kept: true }, flow: { flow_id: "old" } }, { flowId: FLOW_ID, wait: true, timeoutSeconds: "120" });
  assert.deepEqual(config, { other: { kept: true }, flow: { flow_id: FLOW_ID, wait: true, timeout_seconds: 120 } });
});

test("an unusable timeout on a draft that does not wait is written as the default", () => {
  const config = configWithFlow(null, { flowId: FLOW_ID, wait: false, timeoutSeconds: "" });
  assert.deepEqual(config, { flow: { flow_id: FLOW_ID, wait: false, timeout_seconds: 900 } });
});
