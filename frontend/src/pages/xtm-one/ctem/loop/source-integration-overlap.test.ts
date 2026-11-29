// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { ManagedWebhook } from "@/types";
import { overlappingTargets } from "./source-integration-overlap";

function hook(repo: string, target: ManagedWebhook["target"] = "integration"): ManagedWebhook {
  return { hook_id: repo.length, repo, events: [], target, assignment_id: null, webhook_url: "", created_at: "", org: !repo.includes("/") };
}

describe("overlappingTargets (#3040)", () => {
  it("names a target two integrations both deliver from, under each of them", () => {
    const out = overlappingTargets({
      a: [hook("Org-One"), hook("Org-Two")],
      b: [hook("org-one")],
      c: [hook("Org-Three")],
    });
    expect(out).toEqual({ a: ["Org-One"], b: ["Org-One"] });
  });

  it("ignores an assignment's own webhook and an integration not read yet", () => {
    expect(overlappingTargets({ a: [hook("Org-One")], b: [hook("Org-One", "assignment")], c: undefined })).toEqual({});
  });

  it("finds nothing with one integration per organization", () => {
    expect(overlappingTargets({ a: [hook("Org-One")], b: [hook("Org-Two")], c: [hook("Org-Three")], d: [hook("Org-Four")] })).toEqual({});
  });
});
