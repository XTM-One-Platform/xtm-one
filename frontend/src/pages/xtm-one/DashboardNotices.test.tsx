// The dashboard's work-item notice counts what waits for the reader only:
// an agent's own waits (blocked on a pull request, a deployment, another
// item) never turn the home page red. It is built from data (#6243): the
// exact count, at most three one-line rows (question or title, who asks,
// age), never the agent's blocked_reason and never an id.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";

import type { WorkItemsWaitingForMe, WorkItemWaitingRow } from "@/hooks/api/useWorkItemApi";
import { renderWithProviders } from "@/testing/providers";
import { DashboardNotices } from "./DashboardNotices";

const waiting = vi.hoisted(() => ({
  data: { count: 0, items: [], oldest: null } as WorkItemsWaitingForMe,
}));

vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useWorkItemsWaitingForMe: () => ({ data: waiting.data }),
}));
vi.mock("@/hooks/api/useIntegrationApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useIntegrationApi")>()),
  useIntegrations: () => ({ data: [] }),
}));
vi.mock("@/components/ui/enterprise-upsell", () => ({ EnterpriseUpsellNotice: () => null }));
vi.mock("./ModelConfigWarnings", () => ({ ModelConfigWarnings: () => null }));
vi.mock("./KBHealthWarnings", () => ({ KBHealthWarnings: () => null }));

function Location() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

function renderNotices() {
  return renderWithProviders(
    <MemoryRouter>
      <DashboardNotices />
      <Location />
    </MemoryRouter>,
  );
}

// The blocked_reason an agent wrote on a CTEM gate item, seen on a home dashboard (#6243).
const AGENT_REASON =
  "Gate ctem.validation.non_readonly for CTEM case 2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940. " +
  "Scenario 3fc7246b-...; injects 2ae858ea-... (Nmap TCP connect, OpenAEV assets 0d6d6af3-... + " +
  "control cb0e9f51-...) and 41a8cbe6-... (Nuclei panel scan). Sibling cases a43fef072-... and " +
  "c8479871b-... closed not exposed 18 Dec 2026. Run a390ef58-...";

const ID_LIKE = /[0-9a-f]{7,}|[0-9a-f]{8}-|\b\w+\.\w+_\w+|\b[a-z]+:[a-z0-9-]+/;

const OLDEST = { id: "item-1", title: "Pick a tier", reason: AGENT_REASON, since: "2026-11-03T10:00:00Z" };

function rowsOf(n: number): WorkItemWaitingRow[] {
  return Array.from({ length: Math.min(n, 3) }, (_, i) => ({
    id: `item-${i + 1}`,
    label: i === 0 ? "Run the active scan on the DMZ assets?" : `Approve decision ${i + 1}`,
    owner_name: "CTEM Validation",
    since: new Date(Date.now() - (i + 2) * 3_600_000).toISOString(),
  }));
}

function noticeRows() {
  return screen.queryByTestId("waiting-notice-rows")?.querySelectorAll("li") ?? [];
}

describe("DashboardNotices work-item notice", () => {
  it("renders nothing when nothing waits for the reader", () => {
    waiting.data = { count: 0, items: [], oldest: null };
    renderNotices();
    expect(screen.queryByText(/waiting for you/i)).toBeNull();
    expect(screen.queryByTestId("waiting-notice-rows")).toBeNull();
  });

  it("names each waiting item on one line: its question, who asks and since when, never the agent's reason", () => {
    waiting.data = { count: 2, items: rowsOf(2), oldest: OLDEST };
    renderNotices();
    expect(screen.getByText("2 work items are waiting for you")).toBeTruthy();
    const rows = noticeRows();
    expect(rows).toHaveLength(2);
    expect(within(rows[0] as HTMLElement).getByText("Run the active scan on the DMZ assets?")).toBeTruthy();
    expect(within(rows[0] as HTMLElement).getByTestId("waiting-notice-meta").textContent).toBe("CTEM Validation · 2 hours ago");
    expect(screen.queryByText(/Waiting for you since/)).toBeNull();
    expect(document.body.textContent).not.toContain("ctem.validation");
  });

  it("never shows an id, gate key or run id, even when a row carries the agent's raw text", () => {
    waiting.data = {
      count: 2,
      items: [
        { id: "item-1", label: AGENT_REASON, owner_name: "CTEM Validation", since: null },
        { id: "item-2", label: "a390ef58-...", owner_name: null, since: null },
      ],
      oldest: OLDEST,
    };
    renderNotices();
    const text = screen.getByTestId("waiting-notice-rows").textContent ?? "";
    expect(text).not.toMatch(ID_LIKE);
    // Nothing readable left: the catalogued fallback, never the raw text.
    expect(within(noticeRows()[1] as HTMLElement).getByText("Untitled work item")).toBeTruthy();
  });

  it.each([1, 2, 10])("%i items waiting: at most three rows, each one link cut on one line, the count exact", (n) => {
    waiting.data = { count: n, items: rowsOf(n), oldest: OLDEST };
    renderNotices();
    const rows = noticeRows();
    expect(rows.length).toBe(Math.min(n, 3));
    for (const row of rows) {
      const link = within(row as HTMLElement).getByRole("link");
      // A cut line is named whole by the design-system tooltip, never a native title.
      expect(link.getAttribute("title")).toBeNull();
      expect(link.querySelector("[title]")).toBeNull();
    }
    expect(screen.getByText(n === 1 ? "1 work item is waiting for you" : `${n} work items are waiting for you`)).toBeTruthy();
  });

  it("a long owner name is cut before the question: the meta is capped and the age never cut", () => {
    const longOwner = "CTEM Validation and Remediation Orchestrator for the Europe production estate";
    waiting.data = {
      count: 1,
      items: [{ id: "item-1", label: "Approve the remediation plan for the DMZ web servers?", owner_name: longOwner, since: new Date(Date.now() - 2 * 3_600_000).toISOString() }],
      oldest: OLDEST,
    };
    renderNotices();
    const meta = screen.getByTestId("waiting-notice-meta");
    // The owner name and the age are separate boxes, so the name can be cut while the age
    // stays whole; the name is kept whole in the DOM for its tooltip.
    const ownerText = within(meta).getByText(longOwner);
    const age = within(meta).getByText("2 hours ago");
    expect(ownerText).not.toBe(age);
    expect(ownerText.contains(age)).toBe(false);
    expect(within(noticeRows()[0] as HTMLElement).getByText("Approve the remediation plan for the DMZ web servers?")).toBeTruthy();
    expect(meta.contains(screen.getByText("Approve the remediation plan for the DMZ web servers?"))).toBe(false);
  });

  it("a row opens its item, where the ask is answered", () => {
    waiting.data = { count: 4, items: rowsOf(4), oldest: OLDEST };
    renderNotices();
    fireEvent.click(screen.getByText("Approve decision 2"));
    expect(screen.getByTestId("location").textContent).toBe("/tasks/work-items/item-2");
  });

  it("Review opens the Waiting for me list on All, so every item it counted is listed", () => {
    // The count spans every segment (company-managed items included): Mine would hide them.
    waiting.data = { count: 1, items: rowsOf(1), oldest: OLDEST };
    renderNotices();
    const review = screen.getByRole("button", { name: "Review" });
    expect(review.parentElement?.closest("button")).toBeNull();
    fireEvent.click(review);
    expect(screen.getByTestId("location").textContent).toBe("/tasks/work-items?view=waiting&vis=all");
  });

  it("an older server with no rows still shows the count and Review, never the reason", () => {
    waiting.data = { count: 3, oldest: OLDEST };
    renderNotices();
    expect(screen.getByText("3 work items are waiting for you")).toBeTruthy();
    expect(screen.queryByText(/Gate/)).toBeNull();
    expect(screen.getByRole("button", { name: "Review" })).toBeTruthy();
  });

  it("tags the waiting-for-you banner with data-notice-variant, so a recording's notice watch sees it (#3390)", () => {
    // The Video Studio's app notice detector and hide_app_notices read [data-notice-variant] alone
    // (app_notices.py); the banner a demo films is this DashboardNotice, never the WaitingForYou list.
    waiting.data = { count: 104, items: rowsOf(3), oldest: OLDEST };
    renderNotices();
    const banner = screen.getByText("104 work items are waiting for you").closest("[data-notice-variant]");
    expect(banner?.getAttribute("data-notice-variant")).toBe("warning");
  });

  it("draws a count of 1,000 or more compact, the exact count on hover (#10476)", () => {
    waiting.data = { count: 1234, items: rowsOf(3), oldest: OLDEST };
    renderNotices();
    const title = screen.getByText("1.2K work items are waiting for you");
    expect(title.getAttribute("title")).toBe("1,234");
  });
});
