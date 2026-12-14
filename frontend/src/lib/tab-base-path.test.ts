// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { tabBasePath } from "@/lib/tab-base-path";

describe("tabBasePath", () => {
  it("strips the tab segment when the tab key repeats an earlier segment", () => {
    expect(tabBasePath("/connections/relays/g-1/relays", "relays")).toBe("/connections/relays/g-1");
    expect(tabBasePath("/connections/relays/g-1/diagnostics", "diagnostics")).toBe("/connections/relays/g-1");
  });

  it("strips the tab segment and the nested sub-params after it", () => {
    expect(tabBasePath("/agents/123/config/tooling", "config")).toBe("/agents/123");
    expect(tabBasePath("/agents/123/config", "config")).toBe("/agents/123");
  });

  it("keeps the path when there is no tab", () => {
    expect(tabBasePath("/agents/123", undefined)).toBe("/agents/123");
    expect(tabBasePath("/agents/123", "")).toBe("/agents/123");
  });

  it("matches a whole segment only", () => {
    expect(tabBasePath("/agents/123/runs", "run")).toBe("/agents/123/runs");
  });

  it("treats a tab with regex metacharacters as text", () => {
    expect(tabBasePath("/flows/abc/foo(", "foo(")).toBe("/flows/abc");
    expect(tabBasePath("/flows/abc/x", "a.*")).toBe("/flows/abc/x");
  });
});
