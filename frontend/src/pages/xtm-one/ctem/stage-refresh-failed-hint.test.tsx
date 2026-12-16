// The refresh-failed line of a stage (#5518): a newer run hit an integration
// 401 or 403 and could not assess the stage, so the earlier assessment stays
// and the card and the stage page say why. A 403 is a permission the member's
// account lacks (ask an administrator); a 401 is no usable account (sign in).

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { CtemStageRefreshFailed } from "@/types";
import { StageRefreshFailedHint, refreshFailedKind } from "./stage-refresh-failed-hint";

function hint(...failures: [string, string][]): CtemStageRefreshFailed {
  return {
    at: "2026-12-14T18:00:00Z",
    reason: "integration_access",
    integration_auth_failures: failures.map(([integration, status]) => ({ integration, status, first_tool: null, tools: [] })),
  };
}

describe("refreshFailedKind", () => {
  it("reads a 403 as a missing permission", () => {
    expect(refreshFailedKind(hint(["openaev", "403"]))).toEqual({ kind: "permission", modules: ["openaev"] });
  });

  it("reads a 401 as sign in", () => {
    expect(refreshFailedKind(hint(["opencti", "401"]))).toEqual({ kind: "sign_in", modules: ["opencti"] });
  });

  it("puts sign in first when one module rejected the account", () => {
    expect(refreshFailedKind(hint(["openaev", "403"], ["opencti", "401"]))).toEqual({ kind: "sign_in", modules: ["opencti"] });
  });
});

describe("StageRefreshFailedHint", () => {
  it("tells the member to ask an administrator on a 403", () => {
    renderWithProviders(<StageRefreshFailedHint hint={hint(["openaev", "403"])} />);
    const line = screen.getByTestId("ctem-stage-refresh-failed");
    expect(line.getAttribute("data-kind")).toBe("permission");
    expect(line.textContent).toContain("OpenAEV");
    expect(line.textContent).toContain("Ask an administrator");
    expect(line.textContent).toContain("Showing the previous assessment");
  });

  it("tells the member to sign in once on a 401", () => {
    renderWithProviders(<StageRefreshFailedHint hint={hint(["opencti", "401"])} compact />);
    const line = screen.getByTestId("ctem-stage-refresh-failed");
    expect(line.getAttribute("data-kind")).toBe("sign_in");
    expect(line.textContent).toContain("OpenCTI");
    expect(line.textContent).toContain("sign in");
    expect(line.textContent).not.toContain("administrator");
  });

  it("names both modules when the failure named none", () => {
    renderWithProviders(<StageRefreshFailedHint hint={hint()} />);
    const text = screen.getByTestId("ctem-stage-refresh-failed").textContent ?? "";
    expect(text).toContain("OpenCTI");
    expect(text).toContain("OpenAEV");
  });
});

describe("the card and the stage page render the shared line", () => {
  const card = readFileSync(join(process.cwd(), "src/pages/xtm-one/ctem/CtemStageCard.tsx"), "utf8");
  const page = readFileSync(join(process.cwd(), "src/pages/xtm-one/CtemStageDetail.tsx"), "utf8");

  it("draws it from refresh_failed on both", () => {
    expect(card).toContain("<StageRefreshFailedHint hint={refreshFailed} compact");
    expect(page).toContain("<StageRefreshFailedHint hint={assessmentResp.refresh_failed}");
  });
});
