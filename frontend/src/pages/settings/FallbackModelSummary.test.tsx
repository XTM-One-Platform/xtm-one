// With no fallback model saved, the card names the one the AI Gateway marks (#2596), marked automatic.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { AvailableModel } from "@/types";
import { FallbackModelSummary } from "./FallbackModelSummary";

const GATEWAY_FALLBACK: AvailableModel = { model: "gpt-6-mini", provider: "filigran_gateway", provider_id: "gw" };

const card = (model: string | null, inUse: AvailableModel | null, savedProvider: string | null = null) =>
  renderWithProviders(
    <FallbackModelSummary model={model} savedProvider={savedProvider} inUse={inUse} providers={[]} icon={null} />,
  );

describe("the fallback model card", () => {
  it("names the gateway's model while none is saved", () => {
    card(null, GATEWAY_FALLBACK);
    expect(screen.getByText("gpt-6-mini")).toBeTruthy();
    expect(screen.getByText("Tried first on failover: Filigran AI Gateway")).toBeTruthy();
    expect(screen.getByText("Automatic")).toBeTruthy();
  });

  it("names the saved model, never automatic", () => {
    card("claude-haiku-5-5", GATEWAY_FALLBACK, "Anthropic");
    expect(screen.getByText("claude-haiku-5-5")).toBeTruthy();
    expect(screen.getByText("Tried first on failover: Anthropic")).toBeTruthy();
    expect(screen.queryByText("Automatic")).toBeNull();
  });

  it("flags a retiring marked model (#3624)", () => {
    card(null, { ...GATEWAY_FALLBACK, deprecated: true });
    expect(screen.getByText("Being retired by its provider")).toBeTruthy();
  });

  it("flags a retiring saved model from its listing (#3766)", () => {
    renderWithProviders(
      <FallbackModelSummary
        model="claude-haiku-5-5"
        providerId="an"
        models={[{ model: "claude-haiku-5-5", provider: "anthropic", provider_id: "an", deprecated: true }]}
        savedProvider="Anthropic"
        inUse={null}
        providers={[]}
        icon={null}
      />,
    );
    expect(screen.getByText("Being retired by its provider")).toBeTruthy();
  });

  it("says the provider defaults are used when nothing is marked", () => {
    card(null, null);
    expect(screen.getByText("Provider defaults")).toBeTruthy();
    expect(screen.getByText("Failover uses other configured providers' own default models")).toBeTruthy();
  });
});

describe("the fallback model card with no model in use (#3778)", () => {
  const empty = (state: "not_configured" | "unknown") =>
    renderWithProviders(
      <FallbackModelSummary model={null} savedProvider={null} inUse={null} providers={[]} icon={null} state={state} />,
    );

  it("warns that failover has no model when the gateway marks none", () => {
    empty("not_configured");
    expect(screen.getByText("No fallback model")).toBeTruthy();
    expect(screen.getByTestId("settings.empty-default-not-configured").textContent).toContain("Fallback not configured: the AI Gateway marks no fallback model for this type and none is picked here. Unavailable until an admin picks one: chat failover.");
    expect(screen.queryByText("Failover uses other configured providers' own default models")).toBeNull();
  });

  it("says unknown, not unconfigured, when the gateway listing could not be read", () => {
    empty("unknown");
    expect(screen.getByTestId("settings.empty-default-unknown")).toBeTruthy();
    expect(screen.queryByTestId("settings.empty-default-not-configured")).toBeNull();
  });
});
