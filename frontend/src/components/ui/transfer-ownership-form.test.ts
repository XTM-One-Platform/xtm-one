// The words of an ownership transfer: a refusal by status, the toasts after an
// agent and a fleet transfer.
import { test } from "vitest";
import assert from "node:assert/strict";

import { agentTransferSummary, describeTransferRefusal, fleetTransferSummary, ownerTransferSummary } from "./transfer-ownership-form";

const t = (text: string, values?: Record<string, string | number>) =>
  values ? `${text} ${JSON.stringify(values)}` : text;
const plain = (text: string) => text;

test("a refusal says why per status, the API's words as the detail", () => {
  const forbidden = Object.assign(new Error("Only the owner or an admin can transfer this entity"), { status: 403 });
  assert.deepEqual(describeTransferRefusal(forbidden, "fleet", plain), {
    message: "You are not allowed to transfer this fleet.",
    detail: "Only the owner or an admin can transfer this entity",
  });
  assert.equal(describeTransferRefusal(forbidden, "agent", plain).message, "You are not allowed to transfer this agent.");
  const missing = Object.assign(new Error("Target owner user not found"), { status: 404 });
  assert.equal(describeTransferRefusal(missing, "agent", plain).message, "That person was not found.");
  const inactive = Object.assign(new Error("deactivated"), { status: 400 });
  assert.equal(describeTransferRefusal(inactive, "agent", plain).message, "That person's account is deactivated.");
  assert.deepEqual(describeTransferRefusal("boom", "agent", plain), { message: "The agent was not transferred.", detail: null });
});

test("the agent toast names the new owner and whether the former one keeps access", () => {
  const kept = agentTransferSummary({ transferred: true, owner_name: "Bob", keep_access: true }, "Triage", t);
  assert.equal(kept.title, "Agent transferred");
  assert.equal(kept.variant, "success");
  assert.match(kept.lines[0], /"owner":"Bob"/);
  assert.equal(kept.lines[1], "You keep edit access.");
  const gone = agentTransferSummary({ transferred: true, owner_name: null, keep_access: false }, "Triage", t);
  assert.equal(gone.lines[1], "You no longer have access unless it is shared with you.");
  const same = agentTransferSummary({ transferred: false, owner_name: "Bob", keep_access: false }, "Triage", t);
  assert.equal(same.title, "Nothing changed");
});

test("the fleet toast counts the agents that moved and names those that stayed and the warnings", () => {
  const summary = fleetTransferSummary(
    {
      transferred: true,
      fleet: { name: "Office", owner_name: "Bob" },
      agents_transferred: ["Lead", "Dev"],
      agents_kept: ["Guest"],
      warnings: ["Bob cannot open the workspace 'Office'."],
    },
    false,
    t,
  );
  assert.equal(summary.title, "Fleet transferred");
  assert.equal(summary.variant, "info");
  assert.match(summary.lines[1], /"count":2/);
  assert.match(summary.lines[2], /"names":"Guest"/);
  assert.equal(summary.lines[summary.lines.length - 1], "Bob cannot open the workspace 'Office'.");

  const clean = fleetTransferSummary(
    { transferred: true, fleet: { name: "Office", owner_name: "Bob" }, agents_transferred: [], agents_kept: [], warnings: [] },
    true,
    t,
  );
  assert.equal(clean.variant, "success");
  assert.equal(clean.lines[clean.lines.length - 1], "You keep edit access.");
});

test("an evaluation module transfer says who owns it and that it leaves the former owner's lists", () => {
  const refused = Object.assign(new Error("The new owner must be an active administrator."), { status: 422 });
  // A 422 says why that person cannot take it over: the reason shows unfolded.
  assert.deepEqual(describeTransferRefusal(refused, "evaluation", plain), {
    message: "That person cannot own it.",
    detail: "The new owner must be an active administrator.",
    detailOpen: true,
  });
  assert.equal(describeTransferRefusal(Object.assign(new Error("x"), { status: 500 }), "evaluation", plain).message, "The evaluation was not transferred.");
  assert.equal(describeTransferRefusal(Object.assign(new Error("x"), { status: 403 }), "dataset", plain).message, "You are not allowed to transfer this dataset.");
  const gone = ownerTransferSummary({ transferred: true, owner_name: "Bob", keep_access: false }, "Triage", t);
  assert.equal(gone.title, "Ownership transferred");
  assert.match(gone.lines[0], /"owner":"Bob"/);
  assert.equal(gone.lines[1], "It leaves your lists unless it is shared with you.");
  assert.equal(ownerTransferSummary({ transferred: true, owner_name: null, keep_access: true }, "SFT", t).lines[1], "You keep edit access.");
  assert.equal(ownerTransferSummary({ transferred: false, owner_name: "Bob", keep_access: false }, "SFT", t).title, "Nothing changed");
});
