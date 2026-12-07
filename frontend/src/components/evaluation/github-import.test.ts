/**
 * What the GitHub dataset import (#3420) hands to the assistant and how it sums up
 * a repository - `yarn test:unit`.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { carriesJob } from "../../lib/tool-agents.ts";
import { GITHUB_DATASET_IMPORT_JOB, githubImportPrompt, topLevelFolders } from "./github-import.ts";

const COMMIT = "0123456789abcdef0123456789abcdef01234567";

test("counts files per top-level folder, the root's under /, most files first", () => {
  const files = [
    { path: "README.md", size: 1200 },
    { path: "data/reports/r1.txt", size: 4000 },
    { path: "data/reports/r2.txt", size: 4100 },
    { path: "data/labels.json", size: 900 },
    { path: "src/main.py", size: 300 },
  ];
  assert.deepEqual(topLevelFolders(files), [
    { name: "data/", count: 3 },
    { name: "/", count: 1 },
    { name: "src/", count: 1 },
  ]);
});

test("the message names the repository and the commit that was read", () => {
  const fill = (text: string, values?: Record<string, string>) =>
    text.replace(/\{(\w+)\}/g, (_, key: string) => values?.[key] ?? "");
  const prompt = githubImportPrompt(fill, "owner/name", COMMIT);
  assert.ok(prompt.includes("owner/name"));
  assert.ok(prompt.includes(COMMIT));
});

test("an agent offered for the import carries the whole workflow, not the import alone", () => {
  assert.equal(carriesJob(["platform"], null, GITHUB_DATASET_IMPORT_JOB), true);
  assert.equal(carriesJob(["platform"], { platform: ["import_github_dataset"] }, GITHUB_DATASET_IMPORT_JOB), false);
  assert.equal(
    carriesJob(
      ["platform"],
      {
        platform: [
          "inspect_github_repository",
          "read_github_file",
          "preview_github_dataset_conversion",
          "import_github_dataset",
        ],
      },
      GITHUB_DATASET_IMPORT_JOB,
    ),
    true,
  );
});
