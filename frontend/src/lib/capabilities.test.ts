// SPDX-License-Identifier: Apache-2.0
// What the UI hides follows `/auth/me` `capabilities` (#4093): an administrator holds every
// capability, an older server that sends no list narrows nothing, else the list decides.
import { describe, expect, it } from "vitest";

import { CAPABILITIES, CAPABILITY_HINTS, CAPABILITY_LABELS, hasCapability } from "./capabilities";

describe("hasCapability", () => {
  it("is false before the person is known", () => {
    expect(hasCapability(undefined, "agents.create")).toBe(false);
  });

  it("gives an administrator every capability whatever the list says", () => {
    for (const capability of CAPABILITIES) {
      expect(hasCapability({ role: "admin", capabilities: [] }, capability)).toBe(true);
    }
  });

  it("narrows nothing when the server sends no list (a build before roles)", () => {
    expect(hasCapability({ role: "user" }, "fleets.create")).toBe(true);
  });

  it("follows the list for everyone else", () => {
    const user = { role: "user" as const, capabilities: ["chat.use"] };
    expect(hasCapability(user, "chat.use")).toBe(true);
    expect(hasCapability(user, "agents.create")).toBe(false);
    expect(hasCapability(user, "fleets.create")).toBe(false);
  });

  it("labels and explains every capability", () => {
    for (const capability of CAPABILITIES) {
      expect(CAPABILITY_LABELS[capability]).toBeTruthy();
      expect(CAPABILITY_HINTS[capability]).toBeTruthy();
    }
  });
});
