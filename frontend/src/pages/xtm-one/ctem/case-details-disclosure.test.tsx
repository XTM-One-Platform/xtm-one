// SPDX-License-Identifier: Apache-2.0

// One "Details" disclosure on the case page (#4805, UX round 1 on #4838, B3): a gate's Details, the rest of a
// validation note and the options of a decided remediation open the same way, with the same panel.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { CaseDetailsDisclosure } from "./CaseDetailsDisclosure";

const folder = join(process.cwd(), "src/pages/xtm-one/ctem");

describe("CaseDetailsDisclosure", () => {
  it("is closed by default and opens its panel, bound by aria-controls", () => {
    renderWithProviders(
      <CaseDetailsDisclosure toggleTestId="toggle" panelTestId="panel">
        <span>More facts</span>
      </CaseDetailsDisclosure>,
    );
    const toggle = screen.getByTestId("toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toBe("Details");
    expect(screen.queryByTestId("panel")).toBeNull();
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(toggle.textContent).toBe("Hide details");
    const panel = screen.getByTestId("panel");
    expect(panel.id).toBe(toggle.getAttribute("aria-controls"));
    expect(panel.textContent).toBe("More facts");
  });

  it("is the only place of the CTEM pages that draws the Hide details toggle", () => {
    const owners = readdirSync(folder)
      .filter((name) => name.endsWith(".tsx") && !name.includes(".test."))
      .filter((name) => readFileSync(join(folder, name), "utf8").includes('"Hide details"'));
    expect(owners).toEqual(["CaseDetailsDisclosure.tsx"]);
  });
});
