// SPDX-License-Identifier: Apache-2.0
// Demo copies by the hidden route alone (#3549, Sam, 3 Dec 2026): no demo control on the
// Cases toolbar, list or board, for anyone; `?c_demo=1` lists the demo copies for an
// administrator and is ignored for anyone else; a saved view never keeps it.

import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import CtemCases from "../CtemCases";
import { CASES_DEMO_PARAM, readShowDemo } from "./cases-demo-param";
import { caseViewQuery } from "./cases-saved-views";

const auth = vi.hoisted(() => ({ isAdmin: true }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isAdmin: auth.isAdmin }),
}));

const get = vi.mocked(api.get);
const ZERO = { needs_attention: 0, in_progress: 0, resolved: 0, accepted_risk: 0 };

function casesRead(): string[] {
  return get.mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith("/ctem-cases?"));
}

async function renderAt(url: string) {
  get.mockResolvedValue({ vertical: "cyber", counts: ZERO, cases: [], details_unavailable: [] });
  renderWithProviders(
    <MemoryRouter initialEntries={[url]}>
      <CtemCases />
    </MemoryRouter>,
  );
  await waitFor(() => expect(casesRead().length).toBeGreaterThan(0));
  // The toolbar is drawn once the list answered: Group by is its first pill.
  await screen.findByText("Group by", undefined, { timeout: 5000 });
}

afterEach(() => {
  get.mockReset();
  auth.isAdmin = true;
});

describe("demo copies: hidden route only", () => {
  it.each([
    "/ctem/cases",
    "/ctem/cases/kanban",
    `/ctem/cases?${CASES_DEMO_PARAM}=1`,
    `/ctem/cases/kanban?${CASES_DEMO_PARAM}=1`,
  ])(
    "draws no demo control for an administrator at %s",
    async (url) => {
      await renderAt(url);
      expect(screen.queryByTestId("ctem-cases-demo")).toBeNull();
      expect(screen.queryByText(/demo/i)).toBeNull();
    },
  );

  it("lists no demo copy for an administrator by default", async () => {
    await renderAt("/ctem/cases");
    expect(casesRead().some((u) => u.includes("include_demo=true"))).toBe(false);
  });

  it.each([`/ctem/cases?${CASES_DEMO_PARAM}=1`, `/ctem/cases/kanban?${CASES_DEMO_PARAM}=1`])(
    "lists the demo copies for an administrator at %s",
    async (url) => {
      await renderAt(url);
      expect(casesRead().some((u) => u.includes("include_demo=true"))).toBe(true);
    },
  );

  it("ignores ?c_demo=1 for anyone but an administrator", async () => {
    auth.isAdmin = false;
    await renderAt(`/ctem/cases?${CASES_DEMO_PARAM}=1`);
    expect(casesRead().some((u) => u.includes("include_demo=true"))).toBe(false);
    expect(screen.queryByText(/demo/i)).toBeNull();
  });

  it("reads only 1 as on", () => {
    expect(readShowDemo("1")).toBe(true);
    for (const v of ["0", "true", "", null, undefined]) expect(readShowDemo(v)).toBe(false);
  });

  it("never keeps the hidden route in a saved view", () => {
    expect(caseViewQuery(new URLSearchParams(`state=all&${CASES_DEMO_PARAM}=1&c_group=owner`))).toBe("c_group=owner&state=all");
  });
});
