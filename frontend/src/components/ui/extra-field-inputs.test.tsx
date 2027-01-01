// A select of a provider's extra fields shows the help line its catalog entry declares (#7563).

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";

import { ExtraFieldInputs } from "./extra-field-inputs";

describe("ExtraFieldInputs help on a select", () => {
  const draw = (help?: string) =>
    renderWithProviders(
      <ExtraFieldInputs
        fields={{ scoring: "Use for signal scoring" }}
        values={{ scoring: "off" }}
        onChange={vi.fn()}
        options={{ scoring: [{ value: "off", label: "Off" }, { value: "on", label: "On" }] }}
        inputs={help ? { scoring: { kind: "choice", help } } : undefined}
        helpFor={() => "Where a credential comes from"}
        showSecrets={false}
      />,
    );

  it("draws the line under the select and ties it to the control", () => {
    draw("Works only on a company-managed integration.");
    expect(screen.getByText("Works only on a company-managed integration.")).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Use for signal scoring" })).toHaveAccessibleDescription(
      "Works only on a company-managed integration.",
    );
  });

  it("draws none when the catalog declares none", () => {
    draw();
    expect(screen.queryByText("Where a credential comes from")).toBeNull();
  });
});
