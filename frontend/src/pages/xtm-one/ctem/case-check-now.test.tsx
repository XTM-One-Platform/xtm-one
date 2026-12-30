// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CtemCaseCheck, CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseCheckNowButton, CaseCheckResult, caseCheckBlocked } from "./case-check-now";
import { caseEventLabel } from "./case-events";

const post = vi.hoisted(() => vi.fn());
const ai = vi.hoisted(() => ({ on: true }));
vi.mock("@/lib/api", async (original) => {
  const actual = await original<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post } };
});
vi.mock("@/hooks/usePlatformConfig", async (original) => ({
  ...(await original<typeof import("@/hooks/usePlatformConfig")>()),
  useAgenticAIEnabled: () => ai.on,
}));

const AT = "2026-12-30T09:00:00Z";
const IDLE: CtemCaseCheck = { last: null, unavailable: null };
const kase = (check: CtemCaseCheck = IDLE, state: CtemCaseDetail["state"] = "analyzing") => ({ id: "c1", state, check }) as const;
const last = (over: Partial<NonNullable<CtemCaseCheck["last"]>>): CtemCaseCheck => ({
  last: { state: "read", requested_at: AT, ...over },
  unavailable: null,
});
const button = () => screen.queryByTestId<HTMLButtonElement>("ctem-case-check-now");
const result = () => screen.getByTestId("ctem-case-check-result");

beforeEach(() => {
  ai.on = true;
  post.mockReset().mockResolvedValue(IDLE);
});

describe("CaseCheckNowButton (#7377)", () => {
  it("asks for a check of an open case, with or without a next check", async () => {
    renderWithProviders(<CaseCheckNowButton c={kase()} canAct />);
    expect(button()?.disabled).toBe(false);
    fireEvent.click(button()!);
    await waitFor(() => expect(post).toHaveBeenCalledWith("/ctem-cases/c1/check", {}));
  });

  it("is absent on a closed case, for a reader, and on an older API", () => {
    renderWithProviders(
      <>
        <CaseCheckNowButton c={kase(IDLE, "resolved")} canAct />
        <CaseCheckNowButton c={kase()} canAct={false} />
        <CaseCheckNowButton c={{ id: "c1", state: "analyzing" }} canAct />
      </>,
    );
    expect(button()).toBeNull();
  });

  it.each(["running", "no_fleet", "no_automation"] as const)("is disabled when the server says %s", (reason) => {
    renderWithProviders(<CaseCheckNowButton c={kase({ last: null, unavailable: { reason, until: null } })} canAct />);
    expect(button()?.disabled).toBe(true);
  });

  it("is disabled while AI is off", () => {
    ai.on = false;
    renderWithProviders(<CaseCheckNowButton c={kase()} canAct />);
    expect(button()?.disabled).toBe(true);
  });

  it("opens again once the 10 minutes are over", () => {
    const check: CtemCaseCheck = { last: null, unavailable: { reason: "recent", until: AT } };
    expect(caseCheckBlocked(check, Date.parse(AT) - 1)?.reason).toBe("recent");
    expect(caseCheckBlocked(check, Date.parse(AT))).toBeNull();
  });
});

describe("CaseCheckResult (#7377)", () => {
  it("says the check is running", () => {
    renderWithProviders(<CaseCheckResult c={kase(last({ state: "running" }))} />);
    expect(result().textContent).toContain("Checking this case");
  });

  it("says the source, the time, the devices and the result", () => {
    const check = last({ source: "Scanner", read_at: AT, devices_read: 3, devices_open: 1, devices_not_read: 2, summary: "One is left." });
    renderWithProviders(<CaseCheckResult c={kase(check)} />);
    expect(result().textContent).toMatch(/Checked .*30.*: Scanner was read\. 1 device is still open\. 2 open devices were not read\. One is left\./);
  });

  it("says a failed read as failed, never as zero devices", () => {
    renderWithProviders(<CaseCheckResult c={kase(last({ state: "failed", source: "Scanner", read_at: AT, summary: "It refused." }))} />);
    expect(result().getAttribute("data-state")).toBe("failed");
    expect(result().textContent).toContain("Scanner could not be read. It refused.");
    expect(result().textContent).not.toMatch(/device/);
  });

  it("says a check that ended with no result", () => {
    renderWithProviders(<CaseCheckResult c={kase(last({ state: "failed", source: null, summary: null }))} />);
    expect(result().textContent).toContain("it ended with no result");
  });
});

describe("the History words of a check (#7377)", () => {
  it("tells a check from a loop request", () => {
    expect(caseEventLabel({ kind: "loop_requested", to: "check" })).toBe("Asked for a check of the case");
    expect(caseEventLabel({ kind: "loop_requested", to: null })).toBe("Asked the loop to run again");
    expect(caseEventLabel({ kind: "case_check", to: "failed" })).toBe("The check failed");
  });
});
