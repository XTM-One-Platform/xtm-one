// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import en from "@/i18n/lang/en.json";
import { unsignedImpact } from "./GitHubWebhookTargets";

/** #2854: the 409 of `ensure_secret` on an integration with unsigned receivers becomes a confirmation, never a failure. */
describe("unsignedImpact", () => {
  it("reads the receivers the refusal names", () => {
    const e = Object.assign(new Error("x"), {
      status: 409,
      detail: { code: "webhook_secret_breaks_unsigned", managed_webhooks: 1, assignment_triggers: 2 },
    });
    expect(unsignedImpact(e)).toEqual({ webhooks: 1, triggers: 2 });
  });

  it("leaves every other error to the error path", () => {
    expect(unsignedImpact(Object.assign(new Error("x"), { status: 409, detail: "A webhook already exists" }))).toBeNull();
    expect(unsignedImpact(Object.assign(new Error("x"), { status: 422, detail: { code: "webhook_secret_breaks_unsigned" } }))).toBeNull();
    expect(unsignedImpact(null)).toBeNull();
  });

  it("states that unsigned deliveries stop until they carry the new secret", () => {
    const keys = Object.keys(en).filter((k) => k.includes("already receives unsigned deliveries"));
    expect(keys).toHaveLength(1);
    expect(keys[0]).toContain("stop being accepted until they carry the new secret");
  });
});
