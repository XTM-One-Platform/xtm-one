// Settings > Platform and the XTM Hub registration card (#3596): the card stays
// here in XTM One mode, whatever the Filigran Experience flag says; the flag
// only adds a second place for it, on that page. The Enterprise License card
// stays here too, flag on or off, in both modes (#3595).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({ xtmOne: true, flag: false, resolved: true, error: false }));

// The platform settings answer empty, so the section renders its cards; every other read waits.
vi.mock("@/lib/api", () => ({
  api: {
    get: (path: string) => (path === "/settings/platform" ? Promise.resolve({}) : new Promise(() => {})),
    put: () => new Promise(() => {}),
    post: () => new Promise(() => {}),
    delete: () => new Promise(() => {}),
  },
}));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: (name: string) => name === "FILIGRAN_EXPERIENCE" && state.flag,
  useFeatureFlagResolved: (name: string) => ({
    enabled: name === "FILIGRAN_EXPERIENCE" && state.flag,
    isResolved: state.resolved,
    isError: state.error,
  }),
}));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useIsXtmOne: () => state.xtmOne,
}));
vi.mock("./XtmHubRegistrationCard", () => ({
  XtmHubRegistrationCard: () => <div id="xtm-hub" data-testid="xtm-hub-registration-card" />,
}));

import { ParametersSection } from "./ParametersSection";

describe("Settings > Platform, the XTM Hub registration card", () => {
  beforeEach(() => {
    state.xtmOne = true;
    state.flag = false;
    state.resolved = true;
    state.error = false;
  });

  /** The section, once the settings have loaded and it draws its cards instead of the spinner. */
  async function renderSection() {
    const view = renderWithProviders(<MemoryRouter><ParametersSection /></MemoryRouter>);
    await waitFor(() => expect(screen.queryByText("Loading...")).not.toBeInTheDocument());
    return view;
  }

  it("is here with the Filigran Experience flag off", async () => {
    await renderSection();
    expect(screen.getByTestId("xtm-hub-registration-card")).toBeInTheDocument();
  });

  it("is still here with the flag on: the Filigran Experience page adds a second place, it does not take the card", async () => {
    state.flag = true;
    await renderSection();
    expect(screen.getByTestId("xtm-hub-registration-card")).toBeInTheDocument();
  });

  it("does not wait for the config: it never reads the flag", async () => {
    state.resolved = false;
    await renderSection();
    expect(screen.getByTestId("xtm-hub-registration-card")).toBeInTheDocument();
  });

  it("scrolls to the card when opened on its anchor, once the settings have loaded", async () => {
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    renderWithProviders(<MemoryRouter initialEntries={["/settings/platform#xtm-hub"]}><ParametersSection /></MemoryRouter>);
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    scrollIntoView.mockRestore();
  });

  it("is absent in Copilot mode, the flag on or off", async () => {
    state.xtmOne = false;
    for (const flag of [false, true]) {
      state.flag = flag;
      const { unmount } = await renderSection();
      expect(screen.queryByTestId("xtm-hub-registration-card")).not.toBeInTheDocument();
      unmount();
    }
  });

  it("keeps the Enterprise License card, with the copy of the mode, the flag on or off (#3595)", async () => {
    for (const xtmOne of [true, false]) {
      for (const flag of [false, true]) {
        state.xtmOne = xtmOne;
        state.flag = flag;
        const { unmount } = await renderSection();
        expect(screen.getByText("Enterprise License")).toBeInTheDocument();
        expect(screen.getByRole("button", { name: "Install License" })).toBeInTheDocument();
        if (xtmOne) {
          expect(screen.getByText("Community Edition: AI is not activated on this deployment.")).toBeInTheDocument();
        } else {
          expect(screen.getByText("No license detected. Install a Filigran license to use this platform.")).toBeInTheDocument();
        }
        unmount();
      }
    }
  });
});
