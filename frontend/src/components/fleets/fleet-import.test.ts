// The "Import fleet" dialog's pure parts: a file refused before it is sent,
// the plan's lines in order, the partial-import gate and the toast.
import { test } from "vitest";
import assert from "node:assert/strict";

import type { FleetSpecPlan } from "@/hooks/api/useFleetApi";

import { canApplyFleetImport, fleetImportRows, fleetImportSummary, fleetSpecFileProblem, FLEET_SPEC_MAX_CHARS } from "./fleet-import";

const t = (text: string, values?: Record<string, string | number>) =>
  values ? `${text} ${JSON.stringify(values)}` : text;

function plan(patch: Partial<FleetSpecPlan> = {}): FleetSpecPlan {
  return {
    dry_run: true,
    applied: false,
    fleet_id: null,
    fleet_slug: "office",
    changes: [
      { object: "member", name: "lead", action: "unchanged", detail: "" },
      { object: "fleet", name: "office", action: "create", detail: "" },
      { object: "agent", name: "dev", action: "create", detail: "from its bundle" },
      { object: "member", name: "dev", action: "add", detail: "" },
    ],
    unresolved: [],
    warnings: [],
    ...patch,
  };
}

test("an empty or oversized file is refused before it is sent", () => {
  assert.equal(fleetSpecFileProblem("  \n", t), "The file is empty.");
  assert.equal(fleetSpecFileProblem("x".repeat(FLEET_SPEC_MAX_CHARS + 1), t), "The file is too large to import: 2 MB at most.");
  assert.equal(fleetSpecFileProblem("{\"apiVersion\": \"xtm-one/fleet/v1\"}", t), null);
});

test("the plan lists what is written first and what stays as it is last, words translated", () => {
  const rows = fleetImportRows(plan(), t);
  assert.deepEqual(
    rows.map((r) => [r.action, r.object, r.name]),
    [
      ["create", "Fleet", "office"],
      ["create", "Agent", "dev"],
      ["add", "Member", "dev"],
      ["unchanged", "Member", "lead"],
    ],
  );
  assert.equal(rows[1].detail, "from its bundle");
  assert.equal(rows[0].actionLabel, "Create");
  // An object kind the dialog does not know is shown as the server named it.
  assert.equal(fleetImportRows(plan({ changes: [{ object: "card", name: "x", action: "update", detail: "" }] }), t)[0].object, "card");
});

test("an unresolved reference blocks the import unless the rest is imported", () => {
  const blocked = plan({ unresolved: ["agent ref 'gone' is unknown here"] });
  assert.equal(canApplyFleetImport(blocked, false), false);
  assert.equal(canApplyFleetImport(blocked, true), true);
  assert.equal(canApplyFleetImport(plan(), false), true);
});

test("the toast counts the changes written, says automations are off and names what was left out", () => {
  const summary = fleetImportSummary(plan({ dry_run: false, applied: true, unresolved: ["agent 'gone'"] }), t);
  assert.equal(summary.title, "Fleet imported");
  assert.equal(summary.variant, "info");
  assert.match(summary.lines[0], /"count":3/);
  assert.equal(summary.lines[1], "Every imported automation is switched off until you turn it on.");
  assert.deepEqual(summary.lines.slice(2), ["Left out:", "agent 'gone'"]);
  assert.equal(fleetImportSummary(plan({ applied: true }), t).variant, "success");
});
