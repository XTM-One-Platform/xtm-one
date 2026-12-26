// The marker of a case whose running version is not read (#2004, #6705): named after what is missing, the
// devices and the open request in the DS tooltip on hover and keyboard focus, never the native title (UX
// round 1 B1 on #2007); never on a closed case, which nobody works any more (#2731).

import { describe, expect, it } from "vitest";
import { act, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { CTEM_OPEN_CASE_STATES, type CtemCaseVersionMissing } from "@/hooks/api/useCtemCasesApi";
import { CaseVersionChip, type CaseVersionFacts } from "./cases-shared";

const TEST_ID = "ctem-case-version-unverified";
const NOTHING: CtemCaseVersionMissing = {
  devices: [],
  device_count: 0,
  no_device: false,
  versions: [],
  request: null,
  restricted_issues: 0,
};

function facts(missing: Partial<CtemCaseVersionMissing> = {}, more: Partial<CaseVersionFacts> = {}): CaseVersionFacts {
  return {
    state: "remediating",
    version_unverified: true,
    version_unverified_code: "not_reported",
    version_missing: { ...NOTHING, ...missing },
    ...more,
  };
}

async function tooltipOf(value: CaseVersionFacts, locale?: "en" | "fr" | "es" | "ja") {
  renderWithProviders(<CaseVersionChip facts={value} />, locale ? { locale } : undefined);
  const chip = screen.getByTestId(TEST_ID);
  act(() => chip.focus());
  return { chip, tooltip: await screen.findByRole("tooltip") };
}

describe("CaseVersionChip", () => {
  it("names the device and the open request, in the DS tooltip on focus", async () => {
    const request = "Which version runs on this server?";
    const { chip, tooltip } = await tooltipOf(facts({ devices: ["server-01"], device_count: 1, request }));
    expect(chip).toHaveTextContent("Version not read");
    expect(chip).toHaveAttribute("tabindex", "0");
    expect(chip.querySelector("[title]")).toBeNull();
    expect(chip).not.toHaveAttribute("title");
    expect(tooltip).toHaveTextContent("Version not read on server-01.");
    expect(tooltip).toHaveTextContent(`Open request: ${request}`);
  });

  it("names the first devices and counts the others", async () => {
    const { tooltip } = await tooltipOf(facts({ devices: ["a-1", "a-2"], device_count: 5 }));
    expect(tooltip).toHaveTextContent("Version not read on a-1, a-2, and 3 more.");
  });

  it("says when no device is named, when issues are restricted and when the inventory did not answer", async () => {
    const { tooltip } = await tooltipOf(facts({ no_device: true, restricted_issues: 2 }, { version_inventory_unread: "pending" }));
    expect(tooltip).toHaveTextContent("No running version was reported.");
    expect(tooltip).toHaveTextContent("At least one issue names no device.");
    expect(tooltip).toHaveTextContent("2 issues you cannot see are not detailed here.");
    expect(tooltip).toHaveTextContent("The inventory could not be read just now.");
    expect(tooltip).not.toHaveTextContent("Open request");
  });

  it("names the version OpenCTI does not know, from the code and never the English reason", async () => {
    const value = facts({ versions: ["17.1"] }, { version_unverified_code: "not_known", version_unverified_reason: "other words" } as Partial<CaseVersionFacts>);
    const { chip, tooltip } = await tooltipOf(value);
    expect(chip).toHaveTextContent("Version not known");
    expect(tooltip).toHaveTextContent("OpenCTI does not know the running version 17.1");
  });

  it("draws nothing when no version is missing", () => {
    renderWithProviders(<CaseVersionChip facts={{ state: "analyzing", version_unverified: false }} />);
    expect(screen.queryByTestId(TEST_ID)).toBeNull();
  });

  it.each(CTEM_OPEN_CASE_STATES)("shows on an open %s case", (state) => {
    renderWithProviders(<CaseVersionChip facts={facts({}, { state })} />);
    expect(screen.getByTestId(TEST_ID)).toHaveTextContent("Version not read");
  });

  it.each(["mitigated_watching", "resolved", "accepted_risk"] as const)("draws nothing on a closed %s case", (state) => {
    renderWithProviders(<CaseVersionChip facts={facts({}, { state })} />);
    expect(screen.queryByTestId(TEST_ID)).toBeNull();
  });

  it("reads in French", async () => {
    const { chip, tooltip } = await tooltipOf(facts({ devices: ["server-01"], device_count: 1 }), "fr");
    expect(chip).toHaveTextContent("Version non relev\u00e9e");
    expect(tooltip).toHaveTextContent("Version non relev\u00e9e sur server-01.");
  });
});
