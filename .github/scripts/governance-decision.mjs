// Governance decision gate, run by .github/workflows/governance-decision.yml
// (dev-docs/ADRs/administrator-oversight.md). A pull request that changes who
// can see, edit or administer what fails unless it carries the
// `governance-decision` label, applied by an approver, and its body links an
// ADR under dev-docs/ADRs/ changed in the pull request or present on the base.
// Dependency-free on purpose: Node's own fetch, nothing to install.
import { appendFileSync, readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

export const LABEL = "governance-decision";
export const ADR_DIR = "dev-docs/ADRs/";
export const DEFAULT_APPROVERS = ["SamuelHassine"];

// The contract as a whole: any change to these files is a governance change.
export const WHOLE_FILES = [
  "dev-docs/ADRs/administrator-oversight.md",
  ".github/workflows/governance-decision.yml",
  ".github/workflows/governance-decision-test.yml",
  ".github/scripts/governance-decision.mjs",
];

// Files where only some lines are the contract: a hunk is protected when one
// of its changed lines, the enclosing definition GitHub prints in its header,
// or a definition or heading context line above a changed line (an edit within
// three lines of a `def`, which GitHub does not print in the header) matches
// the pattern.
export const LINE_RULES = [
  {
    path: /^backend\/app\/api\/v1\/helpers\.py$/,
    pattern:
      /\b(user_visible_filter|user_visible_query|visible_to_user_column_clause|hidden_rows_excluded|can_manage_as|can_manage|can_manage_entity|can_view_agent_chats|get_manageable_entity|admin_reaches_personal_rows|integration_account_holder|list_scope_admin_bypass|agent_tool_admin_bypass|require_admin_for_company_managed|handle_company_managed_toggle|toggle_company_managed_list_field|assignment_visible_filter)\b/,
  },
  { path: /^backend\/app\/api\/deps\.py$/, pattern: /\b(require_admin|is_admin)\b/ },
  { path: /^backend\/app\/models\/.+\.py$/, pattern: /\b(admin_reaches_personal_rows|is_admin|is_platform_admin)\b/ },
  {
    path: /^(AGENTS\.md|backend\/app\/api\/AGENTS\.md|dev-docs\/reference\/(entities|backend-api-patterns)\.md)$/,
    pattern: /admins? (see|sees|reach|reaches|edit|edits)\b|admin reach|admin bypass|admin_reaches|three[- ]tier|visibility|can_manage|break_glass|governance/i,
  },
];

// A context line that opens a definition or a section: the scope of the
// changed lines below it.
const SCOPE_LINE = /^\s*(?:(?:async\s+)?def\s|class\s|#{1,6}\s)/;

// The hunks of a unified diff: the header's context, the changed lines and
// the scope lines (definitions, headings) seen above a changed line.
export function hunks(patch) {
  const out = [];
  let scope = null;
  for (const line of (patch ?? "").split("\n")) {
    const header = /^@@ [^@]* @@ ?(.*)$/.exec(line);
    if (header) {
      out.push({ context: header[1], changed: [], scopes: [] });
      scope = null;
    } else if (!out.length) continue;
    else if (line.startsWith("+") || line.startsWith("-")) {
      const hunk = out.at(-1);
      if (scope !== null && !hunk.scopes.includes(scope)) hunk.scopes.push(scope);
      hunk.changed.push(line.slice(1));
    } else if (line.startsWith(" ") && SCOPE_LINE.test(line.slice(1))) scope = line.slice(1);
  }
  return out;
}

// Why a changed file touches the access-control contract, or null.
export function protectedReason(file) {
  const names = [file.filename, file.previous_filename].filter(Boolean);
  for (const name of names) {
    if (WHOLE_FILES.includes(name)) return `${name}: the governance contract itself`;
  }
  for (const name of names) {
    const rule = LINE_RULES.find((candidate) => candidate.path.test(name));
    if (!rule) continue;
    // GitHub leaves the patch out of a very large diff: judged protected.
    if (file.patch === undefined || file.patch === null) return `${name}: diff too large to read, judged protected`;
    for (const hunk of hunks(file.patch)) {
      const hit = [hunk.context, ...hunk.scopes, ...hunk.changed].find((text) => rule.pattern.test(text));
      if (hit !== undefined) return `${name}: ${hit.trim().slice(0, 120)}`;
    }
  }
  return null;
}

// Every ADR path the body names (a relative path or a GitHub link).
export function adrLinks(body) {
  const found = (body ?? "").match(/dev-docs\/ADRs\/[A-Za-z0-9._\/-]+\.md/g) ?? [];
  return [...new Set(found)];
}

// Who applied the label last, from the issue events (oldest first).
export function lastLabeler(events) {
  let actor = null;
  for (const event of events ?? []) {
    if (event.label?.name?.toLowerCase() !== LABEL) continue;
    if (event.event === "labeled") actor = event.actor?.login ?? null;
    if (event.event === "unlabeled") actor = null;
  }
  return actor;
}

const sameLogin = (a, b) => typeof a === "string" && typeof b === "string" && a.toLowerCase() === b.toLowerCase();

// The decision. `adrsOnBase` lists the linked ADRs found on the base branch.
export function decide({ files, body, labels, events, approvers = DEFAULT_APPROVERS, adrsOnBase = [] }) {
  const reasons = files.map(protectedReason).filter(Boolean);
  if (reasons.length === 0) return { ok: true, protected: [], problems: [], removeLabel: false };

  const problems = [];
  const labelled = (labels ?? []).some((label) => label.toLowerCase() === LABEL);
  const labeler = lastLabeler(events);
  const approved = labelled && approvers.some((login) => sameLogin(login, labeler));
  const removeLabel = labelled && labeler !== null && !approved;
  if (!labelled) problems.push(`the label \`${LABEL}\` is missing: an approver (${approvers.join(", ")}) applies it once the decision is logged`);
  else if (!approved) problems.push(`the label \`${LABEL}\` was applied by ${labeler ?? "an unknown actor"}, not by an approver (${approvers.join(", ")})`);

  const changedAdrs = new Set(
    files.filter((file) => file.status !== "removed" && file.filename.startsWith(ADR_DIR)).map((file) => file.filename),
  );
  const links = adrLinks(body);
  const valid = links.filter((path) => changedAdrs.has(path) || adrsOnBase.includes(path));
  if (links.length === 0) problems.push(`the body links no ADR: add the path of the decision record under \`${ADR_DIR}\``);
  else if (valid.length === 0) problems.push(`no linked ADR exists in this pull request or on the base branch: ${links.join(", ")}`);

  return { ok: problems.length === 0, protected: reasons, problems, removeLabel, adrs: valid };
}

export function summarize(decision) {
  if (decision.protected.length === 0) return "### Governance decision: passed\n\nNo change to the access-control contract.";
  const lines = [`### Governance decision: ${decision.ok ? "passed" : "failed"}`, "", "Access-control contract changes:"];
  lines.push(...decision.protected.map((reason) => `- ${reason}`));
  if (decision.ok) lines.push("", `Decision record: ${decision.adrs.join(", ")}`);
  else lines.push("", "Missing:", ...decision.problems.map((problem) => `- ${problem}`));
  lines.push("", "Rule: dev-docs/ADRs/administrator-oversight.md (a change to who can see, edit or administer what is a governance change).");
  return lines.join("\n");
}

async function main() {
  const token = process.env.GH_TOKEN;
  const repo = process.env.GITHUB_REPOSITORY;
  const event = JSON.parse(readFileSync(process.env.GITHUB_EVENT_PATH, "utf8"));
  const approvers = (process.env.GOVERNANCE_APPROVERS || DEFAULT_APPROVERS.join(","))
    .split(",")
    .map((login) => login.trim())
    .filter(Boolean);

  async function api(method, path) {
    const response = await fetch(`https://api.github.com${path}`, {
      method,
      headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${token}`, "X-GitHub-Api-Version": "2022-11-28" },
    });
    if (response.status === 404) return null;
    if (!response.ok) throw new Error(`${method} ${path}: HTTP ${response.status}`);
    return response.status === 204 ? true : response.json();
  }
  async function all(path) {
    const items = [];
    for (let page = 1; ; page++) {
      const batch = (await api("GET", `${path}${path.includes("?") ? "&" : "?"}per_page=100&page=${page}`)) ?? [];
      items.push(...batch);
      if (batch.length < 100) return items;
    }
  }

  // A merge queue run names its pull request in the queue branch.
  let number = event.pull_request?.number;
  if (!number && event.merge_group) number = Number(/\/pr-(\d+)-/.exec(event.merge_group.head_ref ?? "")?.[1]);
  if (!number) throw new Error("No pull request found in the event.");

  const pr = await api("GET", `/repos/${repo}/pulls/${number}`);
  const files = await all(`/repos/${repo}/pulls/${number}/files`);
  const events = await all(`/repos/${repo}/issues/${number}/events`);
  const adrsOnBase = [];
  for (const path of adrLinks(pr.body)) {
    const found = await api("GET", `/repos/${repo}/contents/${path}?ref=${encodeURIComponent(pr.base.sha)}`);
    if (found) adrsOnBase.push(path);
  }

  const decision = decide({
    files,
    body: pr.body,
    labels: pr.labels.map((label) => label.name),
    events,
    approvers,
    adrsOnBase,
  });
  if (decision.removeLabel) {
    // A read-only token (a fork's pull request) cannot remove it: the check
    // still refuses the label.
    await api("DELETE", `/repos/${repo}/issues/${number}/labels/${encodeURIComponent(LABEL)}`).catch(() => null);
  }
  const summary = summarize(decision);
  console.log(summary);
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${summary}\n`);
  process.exitCode = decision.ok ? 0 : 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await main();
}
