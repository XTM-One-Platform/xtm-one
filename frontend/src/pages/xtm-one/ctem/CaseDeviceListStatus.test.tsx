// How old the device list of a case page is (#6303): its date, the refresh behind it, a failed refresh, a first read.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { ctemCaseDevicesPollInterval, type CtemCaseDeviceList } from "@/hooks/api/useCtemCasesApi";
import { CaseAssetsPendingCard, CaseDeviceListStatus } from "./CaseDeviceListStatus";

function list(state: CtemCaseDeviceList["state"], as_of: string | null = "2026-12-30T09:00:00Z"): CtemCaseDeviceList {
  return { state, as_of, failed_at: state === "failed" ? "2026-12-30T09:05:00Z" : null };
}

describe("CaseDeviceListStatus", () => {
  it("dates a list that is up to date, and says nothing else", () => {
    renderWithProviders(<CaseDeviceListStatus list={list("current")} />);
    expect(screen.getByTestId("ctem-case-device-list-as-of")).toBeInTheDocument();
    // Mounted for a screen reader and truly empty: the gap beside the date is given back only then (UX round 1 B2 on #7400).
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("says that a newer list is being read, beside the date of the one shown", () => {
    renderWithProviders(<CaseDeviceListStatus list={list("updating")} />);
    expect(screen.getByTestId("ctem-case-device-list-as-of")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Refreshing...");
  });

  it("says that the last update failed, never that the list is current", () => {
    renderWithProviders(<CaseDeviceListStatus list={list("failed")} />);
    expect(screen.getByRole("status")).toHaveTextContent("The last update failed, trying again");
  });

  it("draws nothing on an API that does not date the list", () => {
    renderWithProviders(<CaseDeviceListStatus />);
    expect(screen.queryByTestId("ctem-case-device-list-status")).toBeNull();
  });
});

describe("CaseAssetsPendingCard", () => {
  it("says that the devices are being read", () => {
    renderWithProviders(<CaseAssetsPendingCard list={list("pending", null)} />);
    expect(screen.getByRole("status")).toHaveTextContent("Reading the devices of this case");
  });

  it("says that the first read failed", () => {
    renderWithProviders(<CaseAssetsPendingCard list={list("failed", null)} />);
    expect(screen.getByRole("status")).toHaveTextContent("The devices of this case could not be read, trying again");
  });
});

describe("ctemCaseDevicesPollInterval: the list arrives with no click", () => {
  it("reads the case again while a list is on its way, later after a failure, never once it is current", () => {
    expect(ctemCaseDevicesPollInterval(list("pending", null), "success")).toBe(2_000);
    expect(ctemCaseDevicesPollInterval(list("updating"), "success")).toBe(2_000);
    expect(ctemCaseDevicesPollInterval(list("failed"), "success")).toBe(35_000);
    expect(ctemCaseDevicesPollInterval(list("current"), "success")).toBe(false);
    expect(ctemCaseDevicesPollInterval(undefined, "success")).toBe(false);
    expect(ctemCaseDevicesPollInterval(list("updating"), "error")).toBe(false);
  });
});
