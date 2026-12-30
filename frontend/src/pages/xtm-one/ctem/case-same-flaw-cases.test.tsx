// SPDX-License-Identifier: Apache-2.0

import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseSameFlaw } from "@/hooks/api/useCtemCasesApi";
import { CaseSameFlawCases } from "./CaseSameFlawCases";

const other = (id: string, cves: string[]) => ({ id, title: `Apply KB-${id} to Widget Server`, cves });

const draw = (cases: CtemCaseSameFlaw[] | undefined) =>
  renderWithProviders(
    <MemoryRouter>
      <CaseSameFlawCases cases={cases} />
    </MemoryRouter>,
  );

describe("CaseSameFlawCases (#7356)", () => {
  it("draws nothing without another case, or on an older API", () => {
    draw([]);
    draw(undefined);
    expect(screen.queryByTestId("ctem-case-same-flaw")).toBeNull();
  });

  it("links the other case by its title and names the CVE they share", () => {
    draw([other("2", ["CVE-2026-10001"])]);
    expect(screen.getByRole("link", { name: "Apply KB-2 to Widget Server" })).toHaveAttribute("href", "/ctem/cases/2");
    expect(screen.getByTestId("ctem-case-same-flaw")).toHaveTextContent("Another open case fixes the same CVE with a different update:");
    expect(screen.getByText("CVE-2026-10001")).toBeInTheDocument();
  });

  it("names three CVEs and counts the rest", () => {
    const cves = [1, 2, 3, 4, 5].map((n) => `CVE-2026-1000${n}`);
    draw([other("2", cves), other("3", cves.slice(0, 1))]);
    expect(screen.getAllByRole("link")).toHaveLength(2);
    expect(screen.getByTestId("ctem-case-same-flaw")).toHaveTextContent("CVE-2026-10003 +2 more");
    expect(screen.queryByText(/CVE-2026-10004/)).toBeNull();
  });
});
