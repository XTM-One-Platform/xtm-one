// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";

import type { AvailableModel } from "@/types";

import { fallbackChoice, keptFallback, mediaFallbackRefusal } from "./MediaFallbackField";

const t = (key: string, values?: Record<string, string>) =>
  Object.entries(values ?? {}).reduce((text, [name, value]) => text.replace(`{${name}}`, value), key);
const refused = (detail: unknown) => Object.assign(new Error("x"), { status: 422, detail });

const models = [
  { model: "gpt-image-1", provider: "openai", provider_id: "p1" },
  { model: "imagen-4", provider: "gemini", provider_id: "p2" },
] as AvailableModel[];

describe("media fallback choice (#3020)", () => {
  it("clears the fallback the new default takes", () => {
    expect(keptFallback("p2::imagen-4", "p2::imagen-4")).toBe("");
  });

  it("keeps a fallback other than the new default", () => {
    expect(keptFallback("p1::gpt-image-1", "p2::imagen-4")).toBe("p2::imagen-4");
    expect(keptFallback("", "p2::imagen-4")).toBe("p2::imagen-4");
  });

  it("writes None as an empty model and no provider", () => {
    expect(fallbackChoice(models, "")).toEqual({ model: "", providerId: null });
  });

  it("resolves the provider of a bare model id from the offerings", () => {
    expect(fallbackChoice(models, "imagen-4")).toEqual({ model: "imagen-4", providerId: "p2" });
    expect(fallbackChoice(models, "p1::gpt-image-1")).toEqual({ model: "gpt-image-1", providerId: "p1" });
  });

  it("words a coded refusal for the kind it names, in a catalog phrase", () => {
    const error = refused({ code: "fallback_is_default", kind: "speech", model: "tts-1", message: "English" });
    expect(mediaFallbackRefusal(error, "speech", t)).toBe("tts-1 is already the default model: pick another fallback, or None.");
    expect(mediaFallbackRefusal(error, "music", t)).toBeUndefined();
  });

  it("leaves any other error to the global toast", () => {
    expect(mediaFallbackRefusal(refused("Plain refusal"), "image", t)).toBeUndefined();
    expect(mediaFallbackRefusal(refused({ code: "ai_disabled" }), "image", t)).toBeUndefined();
    expect(mediaFallbackRefusal(null, "image", t)).toBeUndefined();
  });
});
