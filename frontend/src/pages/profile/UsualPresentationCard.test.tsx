// SPDX-License-Identifier: Apache-2.0
// Profile > Usual presentation template: saved through the person's own
// preferences route (backend/app/services/presentation_preference.py).
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock("@/lib/api", () => ({ api }));

import { UsualPresentationCard } from "./UsualPresentationCard";

const TEMPLATES = [
  { id: "both", name: "Both schemes", supported_schemes: ["dark", "light"] },
  { id: "dark", name: "Dark only", supported_schemes: ["dark"] },
];

function serve(user: object) {
  api.get.mockImplementation((path: string) =>
    Promise.resolve(path === "/auth/me" ? { id: "u1", role: "user", ...user } : TEMPLATES),
  );
}

const template = () => screen.findByRole("combobox", { name: "Template" });
const theme = () => screen.findByRole("combobox", { name: "Theme" });

async function choose(control: HTMLElement, option: string) {
  await waitFor(() => expect(control).toBeEnabled());
  fireEvent.click(control);
  fireEvent.click(await screen.findByRole("option", { name: new RegExp(option) }));
}

describe("UsualPresentationCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.put.mockResolvedValue({});
  });

  it("asks each time until a template is saved", async () => {
    serve({});
    renderWithProviders(<UsualPresentationCard />);
    await waitFor(async () => expect(await template()).toHaveValue("Ask me each time"));
    await choose(await template(), "Both schemes");
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/settings/preferences", {
        preferred_presentation_template_id: "both",
        preferred_presentation_theme: null,
      }),
    );
  });

  it("drops a saved theme the new template cannot wear", async () => {
    serve({ preferred_presentation_template_id: "both", preferred_presentation_theme: "light" });
    renderWithProviders(<UsualPresentationCard />);
    await waitFor(async () => expect(await theme()).toHaveTextContent("Light"));
    await choose(await template(), "Dark only");
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/settings/preferences", {
        preferred_presentation_template_id: "dark",
        preferred_presentation_theme: null,
      }),
    );
  });

  it.each([
    ["gone", null, /no longer exists, or is no longer shared with you/],
    ["dark", "light", /does not support your saved theme/],
  ])("says when the saved choice cannot be used (%s)", async (id, savedTheme, said) => {
    serve({ preferred_presentation_template_id: id, preferred_presentation_theme: savedTheme });
    renderWithProviders(<UsualPresentationCard />);
    expect(await screen.findByText(said)).toBeInTheDocument();
  });
});
