/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * What the GitHub dataset import (#3420) hands to the assistant, the way
 * `fleets/fleet-handoff.ts` does: the tool an agent must carry and the message
 * sent on arrival; and how the dialog sums up a repository's files.
 */
import type { GitHubTreeResponse } from "../../types/index.ts";

/**
 * What an agent must carry to import a GitHub dataset: every function of the
 * workflow the hand-off asks for (read the repository and its files, preview
 * the conversion, import it), as `GITHUB_DATASET_TOOL_NAMES` lists them. An
 * allow list that keeps only the import would leave the assistant unable to
 * do what the message asks.
 */
export const GITHUB_DATASET_IMPORT_JOB = {
  suite: "platform",
  fn: ["inspect_github_repository", "read_github_file", "preview_github_dataset_conversion", "import_github_dataset"],
} as const;

/**
 * The message sent on arrival, naming the commit read here so the assistant
 * imports exactly what the user saw. The user's own choices (a split, the
 * labels to keep) come in the conversation, when the assistant asks.
 */
export function githubImportPrompt(
  t: (text: string, values?: Record<string, string>) => string,
  repository: string,
  commit: string,
): string {
  return t(
    "Import the GitHub repository {repository} at commit {commit} as an evaluation dataset. Read it, tell me what it holds, the dataset family it fits, the transformations it needs and its license, then preview the conversion and import it once I agree.",
    { repository, commit },
  );
}

/** The repository's top-level folders by file count, the files at its root counted as `/`. */
export function topLevelFolders(files: GitHubTreeResponse["files"]): { name: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const { path } of files) {
    const slash = path.indexOf("/");
    const name = slash === -1 ? "/" : `${path.slice(0, slash)}/`;
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
}
