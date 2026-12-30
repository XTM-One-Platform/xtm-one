// SPDX-License-Identifier: Apache-2.0
// Profile > Usual presentation template: saved through the person's own
// preferences route (backend/app/services/presentation_preference.py).
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { ErrorBoundary } from "@/components/ui/error-boundary";
import { renderWithProviders } from "@/testing/providers";

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock("@/lib/api", () => ({ api }));

import { UsualPresentationCard } from "./UsualPresentationCard";

const TEMPLATES = [
  { id: "both", name: "Both schemes", supported_schemes: ["dark", "light"], extra_metadata: { deck_defaults: { theme: "light" } } },
  { id: "dark", name: "Dark only", supported_schemes: ["dark"], extra_metadata: {} },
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

  it("keeps a failed templates list in the card, under the app's query error policy", async () => {
    let failing = true;
    api.get.mockImplementation((path: string) => {
      if (path === "/auth/me") return Promise.resolve({ id: "u1", role: "user" });
      return failing ? Promise.reject(new Error("500")) : Promise.resolve(TEMPLATES);
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, throwOnError: true } } });
    renderWithProviders(
      <ErrorBoundary>
        <p>Rest of the page</p>
        <UsualPresentationCard />
      </ErrorBoundary>,
      client,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("The templates could not be loaded");
    expect(screen.getByText("Rest of the page")).toBeInTheDocument();
    failing = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(async () => expect(await template()).toBeEnabled());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("explains both fields and says which theme the template's own is", async () => {
    serve({ preferred_presentation_template_id: "both" });
    renderWithProviders(<UsualPresentationCard />);
    await waitFor(async () => expect(await theme()).toHaveAccessibleDescription("This template's own theme is Light."));
    expect(await template()).toHaveAccessibleDescription(/to decide in each chat/);
    expect(screen.getAllByLabelText("About this field")).toHaveLength(2);
  });

  it("names the open theme list", async () => {
    serve({});
    renderWithProviders(<UsualPresentationCard />);
    const control = await theme();
    await waitFor(() => expect(control).toBeEnabled());
    fireEvent.click(control);
    const list = await screen.findByRole("listbox", { name: "Theme" });
    expect(within(list).getAllByRole("option")).toHaveLength(3);
  });
});
