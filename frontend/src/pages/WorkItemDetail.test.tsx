// One work item as its own page (`/tasks/work-items/<id>`, #2471): the title,
// the state and the actions at the top, everything the item says below, and a
// Back that returns to the list with the filters the item's link carries.

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { WorkItem } from "@/types";

vi.mock("@/hooks/useAuth", () => ({
  useAuth: () => ({ user: { id: "u1", timezone: "Europe/Paris" }, isAdmin: false }),
}));

const workItemQuery = vi.hoisted(() => ({ current: { data: undefined as unknown, isLoading: false, isError: false } }));
const complete = vi.hoisted(() => ({ mutateAsync: vi.fn(async () => ({})), isPending: false }));
const remove = vi.hoisted(() => ({ mutateAsync: vi.fn(async () => ({})), isPending: false }));
vi.mock("@/hooks/api/useWorkItemApi", () => ({
  useWorkItem: () => workItemQuery.current,
  useCompleteWorkItem: () => complete,
  useDeleteWorkItem: () => remove,
  useRequeueWorkItem: () => ({ mutateAsync: vi.fn(async () => ({})), isPending: false }),
  useAnswerWorkItem: () => ({ mutateAsync: vi.fn(async () => ({})), isPending: false }),
  useAskWorkItem: () => ({ mutateAsync: vi.fn(async () => ({})), isPending: false }),
  useCancelScheduledWorkItem: () => ({ mutate: vi.fn(), isPending: false }),
  useRescheduleScheduledWorkItem: () => ({ mutate: vi.fn(), isPending: false }),
}));

const { default: WorkItemDetail } = await import("./WorkItemDetail");
const { WorkItemBlockers } = await import("@/components/work-items/WorkItemContextParts");

const ID = "11111111-2222-3333-4444-555555555555";

function item(overrides: Partial<WorkItem> = {}): WorkItem {
  return {
    id: ID,
    user_id: "u1",
    is_company_managed: false,
    owner_agent_id: null,
    created_by_agent_id: null,
    title: "Daily note of the marketing graph",
    description: "Read the 120 pages and store each one.",
    payload: {},
    status: "open",
    priority: "high",
    correlation_key: null,
    due_at: null,
    claimed_by_agent_id: null,
    claimed_at: null,
    source: "manual",
    result: null,
    is_stale: false,
    scheduled: null,
    last_activity_at: "2026-10-20T10:00:00Z",
    created_at: "2026-10-20T10:00:00Z",
    updated_at: "2026-10-20T10:00:00Z",
    ...overrides,
  };
}

function Location() {
  const { pathname, search } = useLocation();
  return <p data-testid="location">{`${pathname}${search}`}</p>;
}

function openPage(data: WorkItem | undefined, entry: string | { pathname: string; state: unknown } = `/tasks/work-items/${ID}`) {
  workItemQuery.current = { data, isLoading: false, isError: !data };
  return renderWithProviders(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/tasks/work-items/:itemId" element={<WorkItemDetail />} />
        <Route path="*" element={null} />
      </Routes>
      <Location />
    </MemoryRouter>,
  );
}

const location = () => screen.getByTestId("location").textContent;

afterEach(() => {
  cleanup();
  complete.mutateAsync.mockClear();
  remove.mutateAsync.mockClear();
});

describe("the work item page (#2471)", () => {
  it("shows the title, the state and the actions above the item, with no dialog", () => {
    openPage(item());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Daily note of the marketing graph");
    const header = screen.getByTestId("entity-page-header");
    expect(header.textContent).toContain("Open");
    expect(header.textContent).toContain("High");
    for (const name of ["Delete", "Cancel work item", "Mark done"]) {
      expect(within(header).getByRole("button", { name })).toBeTruthy();
    }
    expect(screen.getByTestId("work-item-detail").textContent).toContain("Read the 120 pages and store each one.");
  });

  it("goes back to the list with the filters its link carries", () => {
    openPage(item(), `/tasks/work-items/${ID}?view=stale&vis=mine`);
    fireEvent.click(screen.getByRole("button", { name: "Back to Work Items" }));
    expect(location()).toBe("/tasks/work-items?view=stale&vis=mine");
  });

  it("goes back where its opener says", () => {
    openPage(item(), {
      pathname: `/tasks/work-items/${ID}`,
      state: { backTo: "/tasks/work-items?view=waiting", backLabel: "Back to Work Items" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Back to Work Items" }));
    expect(location()).toBe("/tasks/work-items?view=waiting");
  });

  it("returns to the list once the item is marked done, after the confirmation", async () => {
    openPage(item(), `/tasks/work-items/${ID}?vis=mine`);
    fireEvent.click(screen.getByRole("button", { name: "Mark done" }));
    expect(complete.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("work-item-close-confirm"));
    await waitFor(() => expect(location()).toBe("/tasks/work-items?vis=mine"));
    expect(complete.mutateAsync).toHaveBeenCalledWith({ id: ID, status: "done", result: undefined });
  });

  it("returns to the list once the item is deleted, after the confirmation", async () => {
    openPage(item());
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(remove.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(location()).toBe("/tasks/work-items"));
    expect(remove.mutateAsync).toHaveBeenCalledWith(ID);
  });

  it("offers no write action on a company-managed item to a non-admin", () => {
    openPage(item({ is_company_managed: true }));
    expect(screen.queryByTestId("entity-page-header-actions")).toBeNull();
  });

  it("says an item it cannot read is unavailable, with the way back", () => {
    openPage(undefined);
    expect(screen.getByText("This work item is no longer available.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Back to Work Items" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Mark done" })).toBeNull();
  });
});

describe("a link to a blocker from Tasks", () => {
  it("keeps the list's filters, so its page goes back to them", () => {
    renderWithProviders(
      <MemoryRouter initialEntries={[`/tasks/work-items/${ID}?view=stale`]}>
        <WorkItemBlockers blockers={[{ id: "b-1", title: "Import first", status: "open", accessible: true }]} />
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: /Import first/ }).getAttribute("href")).toBe("/tasks/work-items/b-1?view=stale");
  });
});
