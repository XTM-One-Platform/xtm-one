// SPDX-License-Identifier: Apache-2.0

/**
 * Several integrations of one provider on one signal source (#3040): the organizations or repositories two of them
 * both deliver from. A delivery from such a target reaches XTM One twice; the signal stays one (its dedupe key is the
 * provider's alert, and the evidence keeps every integration that saw it), but the administrator is told, under each
 * integration concerned, so one of the two webhooks can be removed.
 */
import type { ManagedWebhook } from "@/types";

/** Per integration id, the targets (organization login or owner/name, as GitHub writes them) another integration also covers. */
export function overlappingTargets(hooksByIntegration: Readonly<Record<string, readonly ManagedWebhook[] | undefined>>): Record<string, string[]> {
  const owners = new Map<string, { label: string; ids: Set<string> }>();
  for (const [id, hooks] of Object.entries(hooksByIntegration)) {
    for (const hook of hooks ?? []) {
      if (hook.target !== "integration" || !hook.repo) continue;
      const key = hook.repo.toLowerCase();
      const entry = owners.get(key) ?? { label: hook.repo, ids: new Set<string>() };
      entry.ids.add(id);
      owners.set(key, entry);
    }
  }
  const out: Record<string, string[]> = {};
  for (const { label, ids } of owners.values()) {
    if (ids.size < 2) continue;
    for (const id of ids) (out[id] ??= []).push(label);
  }
  for (const id of Object.keys(out)) out[id].sort((a, b) => a.localeCompare(b));
  return out;
}
