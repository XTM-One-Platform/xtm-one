// Administration > Filigran Experience (#3594): the page of two empty sections,
// and its route, which a flag off, an unanswered config and a deeper path must
// not let through.

import { Suspense } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { renderWithProviders } from "@/testing/providers";

const flag = vi.hoisted(() => ({ on: false, resolved: true, error: false }));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: (name: string) => name === "FILIGRAN_EXPERIENCE" && flag.on,
  useFeatureFlagResolved: (name: string) => ({
    enabled: name === "FILIGRAN_EXPERIENCE" && flag.on,
    isResolved: flag.resolved,
    isError: flag.error,
  }),
}));

import { FeatureFlagGate } from "../App";
import FiligranExperience from "./FiligranExperience";

describe("FiligranExperience", () => {
  it("shows the heading and an Enterprise Edition and an XTM Hub section, both empty", () => {
    renderWithProviders(<FiligranExperience />);
    expect(screen.getByRole("heading", { level: 1, name: "Filigran Experience" })).toBeInTheDocument();
    expect(screen.getByTestId("filigran-experience.enterprise-edition")).toHaveTextContent("Enterprise Edition");
    expect(screen.getByTestId("filigran-experience.xtm-hub")).toHaveTextContent("XTM Hub");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });

  it("is translated in every catalog", () => {
    for (const [locale, title] of [["fr", "Édition Enterprise"], ["es", "Enterprise Edition"], ["ja", "Enterprise Edition"]]) {
      const { unmount } = renderWithProviders(<FiligranExperience />, { locale });
      expect(screen.getByTestId("filigran-experience.enterprise-edition")).toHaveTextContent(title);
      unmount();
    }
  });
});

/**
 * The route, as App.tsx declares it: the path and the gate are read from its
 * source, so the test breaks if the route loses its gate or is made a prefix.
 */
const routeLine = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf8")
  .split("\n")
  .find((line) => line.includes('<Route path="/filigran-experience"'));

describe("the /filigran-experience route", () => {
  function drawRoute(path: string) {
    return renderWithProviders(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/" element={<div>home</div>} />
          <Route
            path="/filigran-experience"
            element={<FeatureFlagGate flag="FILIGRAN_EXPERIENCE"><Suspense fallback={null}><FiligranExperience /></Suspense></FeatureFlagGate>}
          />
          <Route path="*" element={<div>not found</div>} />
        </Routes>
      </MemoryRouter>,
    );
  }

  beforeEach(() => {
    flag.on = false;
    flag.resolved = true;
    flag.error = false;
  });

  it("is declared in App.tsx as an exact path, behind the flag gate, the XTM One mode guard and the admin guard", () => {
    expect(routeLine).toBeDefined();
    expect(routeLine).toContain('<FeatureFlagGate flag="FILIGRAN_EXPERIENCE">');
    expect(routeLine).toContain("<XtmOneRoute>");
    expect(routeLine).toContain("<AdminRoute>");
    expect(routeLine).not.toMatch(/path="\/filigran-experience[/*:]/);
  });

  it("opens the page while the flag is on", async () => {
    flag.on = true;
    drawRoute("/filigran-experience");
    expect(await screen.findByTestId("filigran-experience")).toBeInTheDocument();
  });

  it("redirects away while the flag is off", async () => {
    flag.on = false;
    drawRoute("/filigran-experience");
    expect(await screen.findByText("home")).toBeInTheDocument();
    expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
  });

  it("lets a deeper path fall to not-found, flag on or off, never to the page", async () => {
    for (const on of [true, false]) {
      flag.on = on;
      const { unmount } = drawRoute("/filigran-experience/a/b");
      expect(await screen.findByText("not found")).toBeInTheDocument();
      expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
      unmount();
    }
  });

  it("does not bounce a hard refresh before the config has answered", () => {
    flag.on = false;
    flag.resolved = false;
    drawRoute("/filigran-experience");
    expect(screen.queryByText("home")).not.toBeInTheDocument();
    expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
  });

  it("shows the error state, neither the page nor a redirect, when the config cannot be fetched", () => {
    flag.on = true;
    flag.error = true;
    drawRoute("/filigran-experience");
    expect(screen.getByText("Something went wrong")).toBeInTheDocument();
    expect(screen.queryByText("home")).not.toBeInTheDocument();
    expect(screen.queryByTestId("filigran-experience")).not.toBeInTheDocument();
  });
});
