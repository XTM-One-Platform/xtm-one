// SPDX-License-Identifier: Apache-2.0

// Gate: the filters of an organization sync (OrganizationSyncFilters) stay on the
// Forms standard (Design standards s.2, #3992): a list the source does not list is
// typed as the chips of the shared tag input, never one text box with a separator.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

const SOURCE = readFileSync(resolve(__dirname, "OrganizationSyncFilters.tsx"), "utf8");

describe("OrganizationSyncFilters form standard", () => {
  it("types the Wiz cloud accounts, the AWS regions, the Azure subscriptions and the Kubernetes namespaces as tags", () => {
    expect(SOURCE).toMatch(/const TYPED_LIST: FilterKey\[\] = \["subscription", "regions", "subscriptions", "namespaces"\];/);
    expect(SOURCE).toMatch(/<TagInput[\s\S]*?value=\{typedValues\(key\)\}[\s\S]*?preserveCase[\s\S]*?suggestFromPlatformTags=\{false\}/);
  });

  it("never asks for values separated by a character in a helper", () => {
    expect(SOURCE).not.toMatch(/separated by/);
  });
});
