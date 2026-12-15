// The shared source badge and module pivot (#1357): a module source shows its
// emblem and name; a brand-less source its name alone; the pivot opens the
// entity in a new tab, or is not drawn at all.
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import { ModulePivotLink } from "./module-pivot-link";
import { SourceBadge, isUnknownSource, sourceKeys } from "./source-badge";

describe("SourceBadge", () => {
  it("draws the module's emblem next to its name", () => {
    renderWithProviders(<SourceBadge source="opencti" />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.textContent).toBe("OpenCTI");
    expect(badge.querySelector("img")).not.toBeNull();
  });

  it("names OpenAEV under its identifier", () => {
    renderWithProviders(<SourceBadge source="openaev" />);
    expect(screen.getByTestId("source-badge").textContent).toBe("OpenAEV");
  });

  it("keeps a brand-less source's name with no glyph", () => {
    renderWithProviders(<SourceBadge source="signal" label="Signal" />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.textContent).toBe("Signal");
    expect(badge.querySelector("img, svg")).toBeNull();
  });

  it("marks an unknown free-text key with a neutral glyph, never an integration's look (#2971)", () => {
    renderWithProviders(<SourceBadge source="some-tool" markUnknown />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.textContent).toBe("some-tool");
    expect(badge.getAttribute("data-unknown-source")).toBe("true");
    expect(badge.querySelector("img")).toBeNull();
    expect(badge.querySelector("svg")).not.toBeNull();
  });

  it("keeps a known integration's logo when unknown keys are marked (#2971)", () => {
    renderWithProviders(<SourceBadge source="opencti" markUnknown />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.getAttribute("data-unknown-source")).toBeNull();
    expect(badge.querySelector("img")).not.toBeNull();
  });

  it.each(["microsoft_defender_tvm", "microsoft defender vulnerability management", "ms-defender", "mde", "mdatp"])(
    "draws %s as the Defender integration's name and logo, never the raw string (#5629)",
    (provider) => {
      renderWithProviders(<SourceBadge source={provider} label={provider} markUnknown />);
      const badge = screen.getByTestId("source-badge");
      expect(badge.textContent).toBe("Microsoft Defender XDR");
      expect(badge.getAttribute("data-source")).toBe("defender");
      expect(badge.getAttribute("data-unknown-source")).toBeNull();
      expect(badge.querySelector("img")).not.toBeNull();
      expect(isUnknownSource(provider)).toBe(false);
    },
  );

  it("does not call manual an unknown source (#2971)", () => {
    renderWithProviders(<SourceBadge source="manual" label="Manual" markUnknown />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.getAttribute("data-unknown-source")).toBeNull();
    expect(badge.querySelector("svg")).not.toBeNull();
    expect(isUnknownSource("opencti")).toBe(false);
  });

  it("does not call api an unknown source and gives it its own glyph (#2972, UX r3 B1 on #2984)", () => {
    renderWithProviders(<SourceBadge source="api" label="API" markUnknown />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.textContent).toBe("API");
    expect(badge.getAttribute("data-unknown-source")).toBeNull();
    expect(badge.querySelector("img")).toBeNull();
    expect(badge.querySelector("svg")).not.toBeNull();
    expect(isUnknownSource("api")).toBe(false);
    expect(isUnknownSource("manual")).toBe(false);
    expect(isUnknownSource("zz-unknown-feed")).toBe(true);
  });

  it("draws a source several providers saw by each logo and name, never the joined key (#4013)", () => {
    renderWithProviders(<SourceBadge source="shodan+censys" markUnknown />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.textContent).toBe("Shodan, Censys");
    expect(badge.textContent).not.toContain("+");
    expect(badge.querySelectorAll("img")).toHaveLength(2);
    expect(badge.getAttribute("data-source")).toBe("shodan,censys");
    expect(badge.getAttribute("data-unknown-source")).toBeNull();
    expect(sourceKeys("shodan+censys")).toEqual(["shodan", "censys"]);
    expect(sourceKeys("opencti")).toEqual(["opencti"]);
    expect(isUnknownSource("shodan+censys")).toBe(false);
  });

  it("draws the first two logos then +N past two providers (#4013)", () => {
    renderWithProviders(<SourceBadge source="shodan+censys+gti" markUnknown />);
    const badge = screen.getByTestId("source-badge");
    expect(badge.querySelectorAll("img")).toHaveLength(2);
    expect(badge.textContent).toBe("+1Shodan, Censys, Google Threat Intelligence");
  });

  it("draws its name through TruncatedText, with no native title (UX r1 B1 on #1358)", () => {
    renderWithProviders(<SourceBadge source="a-very-long-brand-less-source-name" />);
    const name = screen.getByText("a-very-long-brand-less-source-name");
    // TruncatedText names a cut text with the design-system tooltip, never a title attribute.
    expect(name.closest("[title]")).toBeNull();
    expect(name.hasAttribute("data-state")).toBe(true);
  });
});

describe("ModulePivotLink", () => {
  it("opens the entity in the module, in a new tab, named by its action", () => {
    renderWithProviders(<ModulePivotLink module="opencti" baseUrl="https://cti.example" id="v-1" />);
    const link = screen.getByRole("link", { name: "Open in OpenCTI" });
    expect(link.getAttribute("href")).toBe("https://cti.example/dashboard/id/v-1");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
  });

  it("draws nothing without a base URL or an id", () => {
    renderWithProviders(
      <>
        <ModulePivotLink module="opencti" baseUrl={null} id="v-1" />
        <ModulePivotLink module="openaev" baseUrl="https://aev.example" id={null} kind="finding" />
      </>,
    );
    expect(screen.queryByTestId("module-pivot-link")).toBeNull();
  });
});
