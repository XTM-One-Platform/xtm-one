// SPDX-License-Identifier: Apache-2.0
// "New presentation" starts on the person's usual template and shows the theme
// that choice resolves to, the template's own default included.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api", () => ({ api }));
vi.mock("./deck-agents", () => ({
  useDeckAgents: () => ({ agents: [], defaultAgentId: null, generalAssistantOffered: true, resolving: false, none: false }),
}));

import { NewPresentationDialog } from "./NewPresentationDialog";

const template = (id: string, supported_schemes: string[], theme?: string) => ({
  id,
  name: id,
  description: "",
  supported_schemes,
  extra_metadata: theme ? { deck_defaults: { theme } } : {},
});
const TEMPLATES = [
  template("Light by default", ["dark", "light"], "light"),
  template("No default", ["dark", "light"]),
  template("Light only", ["light"]),
];

function open(user: object) {
  api.get.mockImplementation((path: string) =>
    Promise.resolve(path === "/auth/me" ? { id: "u1", role: "user", ...user } : TEMPLATES),
  );
  renderWithProviders(
    <MemoryRouter>
      <NewPresentationDialog open onOpenChange={() => {}} />
    </MemoryRouter>,
  );
}

describe("NewPresentationDialog", () => {
  beforeEach(() => vi.clearAllMocks());

  it.each([
    ["Light by default", null, "light"],
    ["Light by default", "dark", "dark"],
    ["No default", null, "dark"],
    ["No default", "light", "light"],
    ["Light only", null, "light"],
  ])("starts on %s, saved theme %s, in %s", async (id, saved, shown) => {
    open({ preferred_presentation_template_id: id, preferred_presentation_theme: saved });
    expect(await screen.findByText(new RegExp(`"${id}" template \\(${shown} theme\\)`))).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: new RegExp(shown, "i") })).toBeChecked();
  });
});
