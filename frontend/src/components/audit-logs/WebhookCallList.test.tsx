// SPDX-License-Identifier: Apache-2.0

import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MAX_AUDIT_LOG_RETENTION_DAYS } from "@/lib/audit-log-retention";
import type { WebhookCall, WebhookCallsResponse, WebhookReachedKind, WebhookReachedObject } from "@/lib/webhook-calls";
import { renderWithProviders } from "@/testing/providers";

const useWebhookCalls = vi.fn();
vi.mock("@/hooks/api/useMiscApi", () => ({ useWebhookCalls: (params: unknown) => useWebhookCalls(params) }));

import { WebhookCallList } from "./WebhookCallList";
import { WebhookSenderList } from "./WebhookSenderList";

const reached = (kind: WebhookReachedKind, id: string, name: string, facts: Partial<WebhookReachedObject> = {}): WebhookReachedObject => ({
  kind,
  id,
  name,
  source_key: null,
  deleted: false,
  outcome: "runs_started",
  reason_code: "",
  runs: [],
  calls: 1,
  ...facts,
});

const CALL: WebhookCall = {
  id: "c1",
  at: "2026-12-28T01:00:00+00:00",
  route: "integration",
  target: "integration:i1",
  target_name: "Our repositories",
  provider: "github",
  provider_name: "GitHub",
  event: "issues.opened",
  address: "203.0.113.7",
  others: false,
  user_agent: "Hookshot",
  size: 2048,
  verdict: "verified",
  proofs: ["signature"],
  reason_code: "",
  reason: "",
  outcome: "runs_started",
  runs: ["r1", "f1", "gone"],
  run_links: [
    { id: "r1", kind: "assignment", name: "Triage", flow_id: null },
    { id: "f1", kind: "flow", name: "Intake", flow_id: "flow1" },
  ],
  method: "POST",
  url: "https://platform.example.com/api/hooks/integrations/i1?token=***",
  reached: {
    objects: [
      reached("assignment", "a1", "Triage", { runs: ["r1"] }),
      reached("assignment", "a2", "On closing", { outcome: "filtered" }),
      reached("assignment", "a3", "Old one", { outcome: "not_started", reason_code: "runs_busy", deleted: true }),
      reached("flow", "flow1", "Intake", { runs: ["f1"] }),
      reached("agent", "g1", "Reviewer", { runs: ["r1"] }),
      reached("conversation", "v1", "Teams", { outcome: "handled" }),
      reached("integration", "i1", "Our repositories"),
    ],
    cut: false,
  },
  count: 1,
  window_seconds: null,
};
const REFUSED: WebhookCall = {
  ...CALL,
  id: "c2",
  target: "integration:i2",
  target_name: null,
  verdict: "refused",
  proofs: [],
  reason_code: "not_authenticated",
  reason: "Invalid GitHub signature",
  outcome: "not_processed",
  runs: [],
  run_links: [],
  method: "",
  url: "",
  reached: null,
};
/** The calls past the counters of one hour, as the API groups them. */
const TOGETHER: WebhookCall = {
  ...REFUSED,
  id: null,
  target: "",
  provider: "",
  provider_name: "",
  address: null,
  others: true,
  verdict: "verified",
  reason_code: "",
  reason: "",
  outcome: "no_match",
  count: 54,
  window_seconds: 3600,
};

const DATA: WebhookCallsResponse = {
  since: "2026-12-21T01:00:00+00:00",
  until: "2026-12-28T01:00:00+00:00",
  counts_since: "2026-12-21T01:00:00+00:00",
  retention_days: 90,
  max_rows_per_hour: 10000,
  calls: [CALL, REFUSED],
  total: 2,
  verdicts: { verified: 1, unverified: 0, refused: 1, url_check: 0 },
  outcomes: { runs_started: 1, not_processed: 1 },
  providers: [{ provider: "github", name: "GitHub", count: 2 }],
  targets: [{ target: "integration:i1", name: "Our repositories", count: 2 }],
  reached: [
    { kind: "integration", id: "i1", name: "Our repositories", source_key: null, deleted: false, count: 2 },
    { kind: "flow", id: "flow1", name: "Intake", source_key: null, deleted: false, count: 1 },
    { kind: "assignment", id: "a3", name: "Old one", source_key: null, deleted: true, count: 1 },
  ],
  senders: [
    { address: "203.0.113.7", others: false, total: 2, verified: 1, unverified: 0, refused: 1, url_check: 0 },
    { address: null, others: true, total: 1, verified: 0, unverified: 0, refused: 1, url_check: 0 },
  ],
  senders_total: 2,
  left_out: 1200,
  not_attributed: 0,
  not_recorded: 0,
};

function Address() {
  const { pathname, search } = useLocation();
  return <output data-testid="address">{pathname + search}</output>;
}

const draw = (at: string) =>
  renderWithProviders(
    <MemoryRouter initialEntries={[at]}>
      <Routes>
        <Route path="/logs/webhook-calls" element={<WebhookCallList />} />
        <Route path="/logs/webhook-senders" element={<WebhookSenderList />} />
      </Routes>
      <Address />
    </MemoryRouter>,
  );

beforeEach(() => {
  useWebhookCalls.mockReturnValue({ data: DATA, isLoading: false, isError: false, refetch: vi.fn() });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe("the webhook calls of the audit logs", () => {
  it("names the target of a call, and says when it no longer exists instead of its id", () => {
    draw("/logs/webhook-calls");
    const [first, second] = screen.getAllByTestId("webhook-call-row");
    expect(first).toHaveTextContent("Our repositories");
    expect(second).toHaveTextContent("Unknown or deleted integration");
    expect(second).not.toHaveTextContent("i2");
  });

  it("opens a call on its proof and its runs, a deleted run said", () => {
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getAllByTestId("webhook-call-row")[0]);
    const detail = screen.getByTestId("webhook-call-detail");
    expect(detail).toHaveTextContent("Verified (Signature)");
    expect(within(detail).getAllByTestId("webhook-call-run").map((link) => link.getAttribute("href"))).toEqual([
      "/operations/executions/r1",
      "/flows/library/flow1?run=f1",
    ]);
    expect(detail).toHaveTextContent("1 run no longer exists");
  });

  it("links what a call reached to its page, and names in plain text what opens nothing", () => {
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getAllByTestId("webhook-call-row")[0]);
    const objects = within(screen.getByTestId("webhook-call-detail")).getAllByTestId("webhook-call-object");
    expect(objects.map((object) => [object.textContent, object.getAttribute("href")])).toEqual([
      ["Our repositories", "/integrations/i1"],
      ["Reviewer", "/agents/g1"],
      ["Triage", "/agents/assignments/a1"],
      ["On closing", "/agents/assignments/a2"],
      ["Old one (deleted)", null],
      ["Intake", "/flows/library/flow1"],
      // An administrator has no page to open another person's conversation on.
      ["Teams", null],
    ]);
  });

  it("says what became of the call at each object, and why", () => {
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getAllByTestId("webhook-call-row")[0]);
    const lines = screen.getAllByTestId("webhook-call-reached").map((line) => line.textContent);
    expect(lines[1]).toContain("Run started");
    expect(lines[2]).toContain("Filtered out");
    expect(lines[3]).toContain("No run started: too many runs");
  });

  it("shows the URL called with its copy button, and says what was not recorded", () => {
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getAllByTestId("webhook-call-row")[0]);
    expect(screen.getByTestId("webhook-call-url")).toHaveTextContent(`POST ${CALL.url}`);
    expect(screen.getByRole("button", { name: "Copy the webhook URL" })).toBeInTheDocument();
    cleanup();
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getAllByTestId("webhook-call-row")[1]);
    expect(within(screen.getByTestId("webhook-call-detail")).getAllByText("Not recorded")).toHaveLength(3);
    expect(screen.queryByTestId("webhook-call-url")).toBeNull();
  });

  it("names the first object of a kind in the list and counts the others", () => {
    draw("/logs/webhook-calls");
    const [first, second] = screen.getAllByTestId("webhook-call-row");
    expect(first).toHaveTextContent("Triage+3");
    expect(second).toHaveTextContent("Not recorded");
  });

  it("says how many calls of an hour reached each object", () => {
    const hour: WebhookCall = {
      ...CALL,
      id: null,
      outcome: "filtered",
      runs: [],
      run_links: [],
      count: 12,
      window_seconds: 3600,
      reached: { objects: [reached("assignment", "a2", "On closing", { outcome: "filtered", calls: 7 })], cut: true },
    };
    useWebhookCalls.mockReturnValue({ data: { ...DATA, calls: [hour], total: 1 }, isLoading: false, isError: false, refetch: vi.fn() });
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getByTestId("webhook-call-row"));
    expect(screen.getByTestId("webhook-call-reached")).toHaveTextContent("Filtered out (7 calls)");
    expect(screen.getByTestId("webhook-call-detail")).toHaveTextContent("More were reached");
  });

  it("writes the calls of an hour compact in the dialog, the exact number on keyboard focus", async () => {
    const hour: WebhookCall = {
      ...CALL,
      id: null,
      runs: [],
      run_links: [],
      count: 4394,
      window_seconds: 3600,
      reached: { objects: [reached("assignment", "a2", "On closing", { outcome: "filtered", calls: 4394 })], cut: false },
    };
    useWebhookCalls.mockReturnValue({ data: { ...DATA, calls: [hour], total: 1 }, isLoading: false, isError: false, refetch: vi.fn() });
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getByTestId("webhook-call-row"));
    const detail = screen.getByTestId("webhook-call-detail");
    expect(detail).toHaveTextContent("Filtered out (4.4K calls)");
    expect(detail).not.toHaveTextContent("4,394");
    const [total, object] = within(detail).getAllByTestId("webhook-call-count");
    expect(total).toHaveTextContent(/^4\.4K$/);
    act(() => object.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent("4,394 calls");
  });

  it("moves the focus into the dialog, and back to the row when it closes", async () => {
    draw("/logs/webhook-calls");
    const [row] = screen.getAllByTestId("webhook-call-row");
    row.focus();
    fireEvent.click(row);
    const dialog = screen.getByRole("dialog");
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(row).toHaveFocus());
  });

  it("keeps room for the target whatever columns are turned on", () => {
    vi.stubGlobal("ResizeObserver", class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1492);
    draw("/logs/webhook-calls");
    const table = screen.getByRole("table");
    const spare = () =>
      parseFloat(table.style.minWidth) -
      within(table)
        .getAllByRole("columnheader")
        .reduce((sum, header) => sum + (parseFloat(header.style.width) || 0), 0);
    fireEvent.click(screen.getByRole("button", { name: /Columns/ }));
    const picker = within(screen.getByRole("group", { name: "Shown columns" }));
    for (const toggle of picker.getAllByRole("button")) if (toggle.getAttribute("aria-pressed") !== "true") fireEvent.click(toggle);
    expect(picker.getAllByRole("button").every((toggle) => toggle.getAttribute("aria-pressed") === "true")).toBe(true);
    expect(within(table).getByRole("columnheader", { name: "Webhook URL" })).toBeInTheDocument();
    expect(spare()).toBeGreaterThanOrEqual(120);
  });

  it("asks for the calls that reached the objects picked in any of its filters", () => {
    draw("/logs/webhook-calls?agent=agent:g1&assignment=flow:flow1");
    expect(useWebhookCalls).toHaveBeenCalledWith(expect.objectContaining({ reached: "agent:g1,flow:flow1" }));
  });

  it("says that calls are counted together, never a mark in place of their senders and targets", () => {
    useWebhookCalls.mockReturnValue({ data: { ...DATA, calls: [TOGETHER], total: 1 }, isLoading: false, isError: false, refetch: vi.fn() });
    draw("/logs/webhook-calls");
    const row = screen.getByTestId("webhook-call-row");
    expect(row).toHaveTextContent("Several webhook URLs");
    expect(row).toHaveTextContent("Other addresses");
    fireEvent.click(row);
    expect(screen.getByRole("dialog")).toHaveTextContent("these calls are counted together");
  });

  it("gives the reason of a refusal as a sentence, the platform's own words under it", () => {
    draw("/logs/webhook-calls");
    fireEvent.click(screen.getAllByTestId("webhook-call-row")[1]);
    const detail = screen.getByTestId("webhook-call-detail");
    expect(detail).toHaveTextContent("The sender could not be authenticated");
    expect(detail).toHaveTextContent("Invalid GitHub signature");
    expect(detail).not.toHaveTextContent("not_authenticated");
  });

  it("says that the call of a run is not listed, unless another filter may hide it", () => {
    useWebhookCalls.mockReturnValue({ data: { ...DATA, calls: [], total: 0 }, isLoading: false, isError: false, refetch: vi.fn() });
    draw("/logs/webhook-calls?run=r1");
    expect(screen.getByText(/not listed\. Calls are deleted after 90 days, and past 10,000 calls/)).toBeInTheDocument();
    cleanup();
    draw("/logs/webhook-calls?run=r1&verdict=refused");
    expect(screen.getByText("No webhook call matches your filters.")).toBeInTheDocument();
  });

  it.each(["webhook-calls", "webhook-calls?run=r1", "webhook-senders"])(
    "reads back past the longest retention with no time range on %s",
    (page) => {
      draw(`/logs/${page}`);
      const oldestKept = Date.now() - MAX_AUDIT_LOG_RETENTION_DAYS * 24 * 60 * 60 * 1000;
      expect(useWebhookCalls).toHaveBeenCalled();
      for (const [params] of useWebhookCalls.mock.calls) {
        expect(Date.parse((params as { date_from: string }).date_from)).toBeLessThan(oldestKept);
      }
    },
  );

  it.each(["address=203.0.113.7", "run=r1"])("counts one filter for %s", (query) => {
    draw(`/logs/webhook-calls?${query}`);
    expect(screen.getByTestId("data-table-filters")).toHaveTextContent(/^Filters1$/);
  });

  it.each(["webhook-calls", "webhook-senders"])("draws the time range of %s in the Filters panel, never a panel inside it", (page) => {
    draw(`/logs/${page}`);
    fireEvent.click(within(screen.getByTestId("data-table-filters")).getByRole("button", { name: /Filters/ }));
    const range = screen.getByRole("group", { name: "Time range" });
    expect(within(range).getByLabelText("From")).toBeInTheDocument();
    expect(within(range).getByLabelText("To")).toBeInTheDocument();
    expect(within(range).queryByRole("button", { name: "Time range" })).toBeNull();
  });

  it("says how many calls are not listed", () => {
    draw("/logs/webhook-calls");
    expect(screen.getByTestId("webhook-calls-gaps")).toHaveTextContent("not listed");
  });

  it("asks for the call of a run, and drops that filter from its pill", () => {
    draw("/logs/webhook-calls?run=r1");
    expect(useWebhookCalls).toHaveBeenCalledWith(expect.objectContaining({ run_id: "r1" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove filter: The call that started a run" }));
    expect(screen.getByTestId("address")).toHaveTextContent("/logs/webhook-calls");
    expect(screen.getByTestId("address")).not.toHaveTextContent("run=");
  });

  it("opens the calls of a sender over the same period, and nothing for the addresses not told apart", () => {
    draw("/logs/webhook-senders?dp=24h");
    const [others, sender] = screen
      .getAllByTestId("webhook-sender-row")
      .sort((a, b) => Number(a.textContent?.includes("203")) - Number(b.textContent?.includes("203")));
    fireEvent.click(others);
    expect(screen.getByTestId("address")).toHaveTextContent("/logs/webhook-senders?dp=24h");
    fireEvent.click(sender);
    expect(screen.getByTestId("address")).toHaveTextContent("/logs/webhook-calls?dp=24h&address=203.0.113.7");
  });
});
