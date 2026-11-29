// SPDX-License-Identifier: Apache-2.0
// A refused media fallback (#3020, UX round 1 B1/B2 on #3031): said under the
// field through the shared SettingsField, the picker marked aria-invalid.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { AvailableModel } from "@/types";

import { MediaFallbackField } from "./MediaFallbackField";

const models = [
  { model: "tts-1", provider: "openai", provider_id: "p1" },
  { model: "eleven-v3", provider: "elevenlabs", provider_id: "p2" },
] as AvailableModel[];

function field(error?: string) {
  return (
    <MediaFallbackField
      id="speech-fallback"
      models={models}
      providers={[]}
      defaultChoice="p1::tts-1"
      value="p2::eleven-v3"
      onValueChange={() => undefined}
      error={error}
    />
  );
}

describe("MediaFallbackField", () => {
  it("marks the picker invalid and says the refusal under it", () => {
    renderWithProviders(field("eleven-v3 is no longer offered by its provider: pick one the list offers."));
    expect(screen.getByRole("alert").textContent).toContain("eleven-v3 is no longer offered by its provider");
    expect(document.querySelector('[aria-invalid="true"]')).not.toBeNull();
  });

  it("shows the helper and no invalid mark without a refusal", () => {
    renderWithProviders(field());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(document.querySelector('[aria-invalid="true"]')).toBeNull();
    expect(screen.getByText(/Serves a generation once when its model fails/)).toBeTruthy();
  });
});
