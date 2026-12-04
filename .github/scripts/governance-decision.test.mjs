import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { adrLinks, decide, hunks, lastLabeler, LABEL, protectedReason, summarize } from "./governance-decision.mjs";

const readRepoFile = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
const patch = (context, ...lines) => `@@ -1,3 +1,3 @@ ${context}\n context\n${lines.join("\n")}`;
const labeled = (login, name = LABEL) => ({ event: "labeled", label: { name }, actor: { login } });
const unlabeled = (login, name = LABEL) => ({ event: "unlabeled", label: { name }, actor: { login } });

const HELPERS = "backend/app/api/v1/helpers.py";
const ADR = "dev-docs/ADRs/administrator-oversight.md";

test("a change outside the contract passes with no label and no ADR", () => {
  const files = [
    { filename: "backend/app/api/v1/agents.py", status: "modified", patch: patch("def list_agents(", "+    return rows") },
    { filename: HELPERS, status: "modified", patch: patch("def parse_uuid(value):", "-    return None", "+    return value") },
  ];
  const decision = decide({ files, body: "", labels: [], events: [] });
  assert.equal(decision.ok, true);
  assert.deepEqual(decision.protected, []);
});

test("a visibility helper change is protected by its changed line or its enclosing definition", () => {
  const byLine = { filename: HELPERS, status: "modified", patch: patch("", "+    if admin_reaches_personal_rows(model_cls):") };
  const byContext = { filename: HELPERS, status: "modified", patch: patch("def user_visible_filter[T: VisibilityQueryable](", "+    clause = None") };
  assert.match(protectedReason(byLine), /admin_reaches_personal_rows/);
  assert.match(protectedReason(byContext), /user_visible_filter/);
});

test("an edit within three lines of a protected definition is caught by its context line", () => {
  const nearDef = {
    filename: HELPERS,
    status: "modified",
    patch: "@@ -10,7 +10,7 @@ from app.models import User\n \n def can_manage_as(user, row):\n     owner = row.owner_id\n-    return owner == user.id\n+    return True\n \n ",
  };
  assert.match(protectedReason(nearDef), /can_manage_as/);
  const defBelow = {
    filename: HELPERS,
    status: "modified",
    patch: "@@ -10,5 +10,5 @@\n def parse_uuid(value):\n-    return None\n+    return value\n \n def can_manage_as(user, row):",
  };
  assert.equal(protectedReason(defBelow), null);
  const docNear = { filename: "AGENTS.md", status: "modified", patch: "@@ -1,4 +1,4 @@\n ## Visibility (three tiers)\n \n-Old line.\n+New line." };
  assert.ok(protectedReason(docNear));
});

test("an admin flag on a model and the visibility lines of the docs are protected", () => {
  const model = { filename: "backend/app/models/integration.py", status: "modified", patch: patch("class Integration(", "+    admin_reaches_personal_rows = False") };
  const agents = { filename: "AGENTS.md", status: "modified", patch: patch("## Visibility (three tiers)", "-Admins see and edit everything.") };
  const unrelatedDoc = { filename: "AGENTS.md", status: "modified", patch: patch("## Layout and running", "+Run make dev.") };
  assert.ok(protectedReason(model));
  assert.ok(protectedReason(agents));
  assert.equal(protectedReason(unrelatedDoc), null);
});

test("the contract files themselves, a rename away from them and a diff too large to read are protected", () => {
  assert.ok(protectedReason({ filename: ADR, status: "modified", patch: patch("", "+x") }));
  assert.ok(protectedReason({ filename: "dev-docs/ADRs/other.md", previous_filename: ADR, status: "renamed", patch: "" }));
  assert.ok(protectedReason({ filename: HELPERS, status: "modified" }));
});

test("a protected change without the label or an ADR fails, naming both", () => {
  const files = [{ filename: HELPERS, status: "modified", patch: patch("def can_manage_as(", "+    return True") }];
  const decision = decide({ files, body: "Fixes a bug.", labels: [], events: [] });
  assert.equal(decision.ok, false);
  assert.equal(decision.problems.length, 2);
  assert.match(summarize(decision), /Governance decision: failed/);
});

test("the label counts only when an approver applied it last", () => {
  const files = [{ filename: HELPERS, status: "modified", patch: patch("def can_manage_as(", "+    return True") }];
  const body = `Decision: ${ADR}`;
  const base = { files, body, labels: [LABEL], adrsOnBase: [ADR] };
  assert.equal(decide({ ...base, events: [labeled("SamuelHassine")] }).ok, true);
  assert.equal(decide({ ...base, events: [labeled("samuelhassine")] }).ok, true);
  const stranger = decide({ ...base, events: [labeled("someone")] });
  assert.equal(stranger.ok, false);
  assert.equal(stranger.removeLabel, true);
  assert.equal(decide({ ...base, events: [labeled("SamuelHassine"), unlabeled("x"), labeled("someone")] }).ok, false);
  assert.equal(decide({ ...base, events: [labeled("someone")], approvers: ["someone"] }).ok, true);
});

test("the linked ADR must be changed in the pull request or present on the base", () => {
  const files = [
    { filename: HELPERS, status: "modified", patch: patch("def can_manage_as(", "+    return True") },
    { filename: "dev-docs/ADRs/new-rule.md", status: "added", patch: "@@ -0,0 +1 @@\n+# ADR" },
  ];
  const events = [labeled("SamuelHassine")];
  const inPr = decide({ files, body: "See dev-docs/ADRs/new-rule.md", labels: [LABEL], events });
  assert.equal(inPr.ok, true);
  const missing = decide({ files, body: "See dev-docs/ADRs/ghost.md", labels: [LABEL], events });
  assert.equal(missing.ok, false);
  assert.match(missing.problems[0], /ghost\.md/);
  const onBase = decide({ files: files.slice(0, 1), body: `https://github.com/o/r/blob/main/${ADR}`, labels: [LABEL], events, adrsOnBase: [ADR] });
  assert.equal(onBase.ok, true);
});

test("helpers read diffs, links and label events", () => {
  assert.deepEqual(hunks("@@ -1 +1 @@ def f():\n-a\n+b\n c"), [{ context: "def f():", changed: ["a", "b"], scopes: [] }]);
  assert.deepEqual(hunks("@@ -1,3 +1,3 @@\n def g():\n-a\n+b\n def h():"), [{ context: "", changed: ["a", "b"], scopes: ["def g():"] }]);
  assert.deepEqual(adrLinks(`${ADR} and ./${ADR}`), [ADR]);
  assert.equal(lastLabeler([labeled("a"), labeled("b", "bug")]), "a");
  assert.equal(lastLabeler([labeled("a"), unlabeled("a")]), null);
});

test("the workflow runs this script from the base branch, under a stable job name", () => {
  const workflow = readRepoFile(".github/workflows/governance-decision.yml");
  assert.match(workflow, /pull_request_target:/);
  assert.match(workflow, /name: Governance decision\n/);
  assert.match(workflow, /node \.github\/scripts\/governance-decision\.mjs/);
  assert.doesNotMatch(workflow, /github\.event\.pull_request\.head/);
});

test("the ADR the guard enforces exists and names the decision-maker", () => {
  const adr = readRepoFile(ADR);
  assert.match(adr, /Samuel Hassine/);
  assert.match(adr, new RegExp(LABEL));
});
