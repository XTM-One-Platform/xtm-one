// With no image model saved or resolved, the card says why (#3778) and names no gateway provider.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { AvailableModel, EmptyDefaultState } from "@/types";
import { ImageModelSummary } from "./ImageModelSummary";
import { MediaFallbackSummary } from "./MediaFallbackField";

const card = (inUse: AvailableModel | null, state?: EmptyDefaultState) =>
  renderWithProviders(
    <ImageModelSummary model={null} providerName="Filigran AI Gateway" inUse={inUse} providers={[]} state={state} />,
  );

describe("the image model card with an empty default", () => {
  it("warns, without naming the gateway, when the gateway marks no image model", () => {
    card(null, "not_configured");
    expect(screen.getByTestId("settings.empty-default-not-configured").textContent).toContain("Not configured: the AI Gateway marks no default model for this type and none is picked here. Unavailable until an admin picks one: image generation.");
    expect(screen.queryByText("Image Provider: Filigran AI Gateway")).toBeNull();
  });

  it("says unknown when the gateway listing could not be read", () => {
    card(null, "unknown");
    expect(screen.getByTestId("settings.empty-default-unknown")).toBeTruthy();
    expect(screen.queryByTestId("settings.empty-default-not-configured")).toBeNull();
    expect(screen.queryByText("Image Provider: Filigran AI Gateway")).toBeNull();
  });

  it("names the resolved model with no warning", () => {
    card({ model: "gpt-image-2", provider: "filigran_gateway", provider_id: "gw" }, "automatic");
    expect(screen.getByText("gpt-image-2")).toBeTruthy();
    expect(screen.getByText("Automatic")).toBeTruthy();
    expect(screen.queryByTestId("settings.empty-default-not-configured")).toBeNull();
  });

  it("keeps the neutral state with no gateway to ask", () => {
    card(null);
    expect(screen.getByText("Image Provider: Filigran AI Gateway")).toBeTruthy();
    expect(screen.queryByTestId("settings.empty-default-not-configured")).toBeNull();
  });
});

describe("a media fallback line with none in use", () => {
  it("warns when the gateway marks no fallback", () => {
    renderWithProviders(
      <MediaFallbackSummary
        model={null}
        providerId={null}
        providers={[]}
        models={[]}
        inUse={null}
        state="not_configured"
        features="speech generation failover"
      />,
    );
    expect(screen.getByTestId("settings.empty-default-not-configured").textContent).toContain("Fallback not configured: the AI Gateway marks no fallback model for this type and none is picked here. Unavailable until an admin picks one: speech generation failover.");
  });
});

describe("the empty-default note on a main model and on a fallback", () => {
  it("says which one it is about", () => {
    renderWithProviders(
      <>
        <ImageModelSummary model={null} providerName={null} inUse={null} providers={[]} state="not_configured" />
        <MediaFallbackSummary model={null} providerId={null} providers={[]} models={[]} inUse={null} state="not_configured" />
      </>,
    );
    const [main, fallback] = screen.getAllByTestId("settings.empty-default-not-configured");
    expect(main.textContent).toMatch(/^Not configured: /);
    expect(fallback.textContent).toMatch(/^Fallback not configured: /);
  });
});

describe("an unknown model in use with no AI Gateway configured", () => {
  it("blames no gateway", () => {
    renderWithProviders(
      <ImageModelSummary model={null} providerName="OpenAI" inUse={null} providers={[]} state="unknown" />,
    );
    const note = screen.getByTestId("settings.empty-default-unknown").textContent ?? "";
    expect(note).toBe("Unknown: the model in use could not be read, so whether one is in use is not known.");
    expect(note).not.toContain("AI Gateway");
  });
});
