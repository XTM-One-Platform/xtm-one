// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CtemCaseCheck, CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseCheckNowButton, CaseCheckResult, caseCheckBlocked } from "./case-check-now";
import { caseEventLabel } from "./case-events";

const post = vi.hoisted(() => vi.fn());
const ai = vi.hoisted(() => ({ on: true, licensed: true }));
vi.mock("@/lib/api", async (original) => {
  const actual = await original<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post } };
});
vi.mock("@/hooks/usePlatformConfig", async (original) => ({
  ...(await original<typeof import("@/hooks/usePlatformConfig")>()),
  useAiEnabled: () => ai.on,
  useAgenticAIEnabled: () => ai.licensed,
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
  ai.licensed = true;
  post.mockReset().mockResolvedValue(IDLE);
});

describe("CaseCheckNowButton (#7377)", () => {
  it("asks for a check of an open case, with or without a next check", async () => {
    renderWithProviders(<CaseCheckNowButton c={kase()} canAct />);
    expect(button()?.disabled).toBe(false);
    fireEvent.click(button()!);
    await waitFor(() => expect(post).toHaveBeenCalledWith("/ctem-cases/c1/check", {}));
  });

  it("keeps the keyboard focus on its place while the check is asked", async () => {
    post.mockReturnValue(new Promise(() => undefined));
    renderWithProviders(<CaseCheckNowButton c={kase()} canAct />);
    button()!.focus();
    fireEvent.click(button()!);
    await waitFor(() => expect(button()?.disabled).toBe(true));
    expect(document.activeElement).toBe(button()!.parentElement);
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

  it("is disabled while AI is off on a licensed platform, and says who can turn it on", async () => {
    ai.on = false;
    renderWithProviders(<CaseCheckNowButton c={kase()} canAct />);
    expect(button()?.disabled).toBe(true);
    fireEvent.click(button()!);
    expect(post).not.toHaveBeenCalled();
    await userEvent.hover(button()!.parentElement!);
    expect((await screen.findAllByText(/AI is disabled on this platform/)).length).toBeGreaterThan(0);
  });

  it("is disabled without a licence", () => {
    ai.licensed = false;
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
    expect(result().textContent).toMatch(/Checked .*30.*: Scanner was read\. 1 device is still open\. 2 open devices were not read\. One is left\.$/);
  });

  it("says a failed read as failed, never as zero devices", () => {
    renderWithProviders(<CaseCheckResult c={kase(last({ state: "failed", source: "Scanner", read_at: AT, summary: "It refused." }))} />);
    expect(result().getAttribute("data-state")).toBe("failed");
    expect(result().textContent).toContain("Scanner could not be read. It refused.");
    expect(result().textContent).not.toMatch(/device/);
  });

  it("drops an id and the sentence naming a tool from the agent's words", () => {
    const id = "8b6f1c2e-0f4a-4d5b-9c3d-1a2b3c4d5e6f";
    const summary = `The scanner refused the connection (case ${id}). Then get_ctem_case_assets was called.`;
    renderWithProviders(<CaseCheckResult c={kase(last({ state: "failed", source: "Scanner", read_at: AT, summary }))} />);
    expect(result().textContent).toMatch(/Scanner could not be read\. The scanner refused the connection\.$/);
  });

  it("says the platform's sentence alone when nothing of the agent's words is left", () => {
    renderWithProviders(
      <CaseCheckResult c={kase(last({ state: "failed", source: "Scanner", read_at: AT, summary: "get_ctem_case_assets failed." }))} />,
    );
    expect(result().textContent).toMatch(/Scanner could not be read\.$/);
  });

  it("cuts a long list of hosts and opens it whole from the keyboard, the focus kept", async () => {
    const user = userEvent.setup();
    renderWithProviders(<CaseCheckResult c={kase(last({ source: "Scanner", read_at: AT, summary: "Still open on srv-a, srv-b, srv-c, srv-d." }))} />);
    expect(result()).toHaveTextContent("srv-a, srv-b and 2 more");
    expect(result()).not.toHaveTextContent("srv-d");
    const more = screen.getByRole("button", { name: "Read more" });
    more.focus();
    await user.keyboard("{Enter}");
    expect(result()).toHaveTextContent("srv-a, srv-b, srv-c, srv-d");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Show less" }));
  });

  it("keeps a long result to two lines, the platform's facts first, and its toggle out of the live region", () => {
    const heights = Object.getOwnPropertyDescriptors(HTMLElement.prototype);
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", { configurable: true, get: () => 96 });
    Object.defineProperty(HTMLElement.prototype, "clientHeight", { configurable: true, get: () => 32 });
    try {
      const summary = "The scanner answered with the state of each device of the case. ".repeat(7);
      renderWithProviders(<CaseCheckResult c={kase(last({ source: "Scanner", read_at: AT, devices_read: 3, devices_open: 1, summary }))} />);
      const text = screen.getByRole("status");
      expect(text).toHaveAttribute("data-clamped", "true");
      expect(text.textContent).toMatch(/^Checked .*: Scanner was read\. 1 device is still open\. The scanner answered/);
      const more = screen.getByRole("button", { name: "Read more" });
      expect(text).not.toContainElement(more);
      fireEvent.click(more);
      expect(text).toHaveAttribute("data-clamped", "false");
    } finally {
      for (const key of ["scrollHeight", "clientHeight"] as const) {
        const original = heights[key];
        if (original) Object.defineProperty(HTMLElement.prototype, key, original);
        else delete (HTMLElement.prototype as unknown as Record<string, unknown>)[key];
      }
    }
  });

  it("writes 1,000 devices or more in short, the exact numbers on hover", () => {
    const check = last({ source: "Scanner", read_at: AT, devices_read: 3000, devices_open: 1237, devices_not_read: 2 });
    renderWithProviders(<CaseCheckResult c={kase(check)} />);
    expect(result().textContent).toMatch(/1\.2K devices are still open\. 2 open devices were not read\./);
    expect(result().textContent).not.toContain("1,237");
    expect(screen.getByRole("img", { name: "Exact numbers" })).toBeInTheDocument();
  });

  it("keeps the full stop of a sentence that ends on a cut list", () => {
    const summary = "Still open on srv-a, srv-b, srv-c and srv-d. The next window is on Sunday.";
    renderWithProviders(<CaseCheckResult c={kase(last({ source: "Scanner", read_at: AT, summary }))} />);
    expect(result()).toHaveTextContent("srv-a, srv-b and 2 more. The next window is on Sunday.");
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
