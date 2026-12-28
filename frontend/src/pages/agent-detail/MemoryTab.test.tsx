// The Memory tab: one data table of the agent's memory (#9378 slice 4f). The API
// pages, filters, searches and sorts; an entry names the object it describes, one
// that no longer holds is marked superseded, and a row opens in place on the whole
// entry, rendered.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import { HOSTILE_URLS } from "@/testing/hostile-urls";
import type { MemoryListParams } from "@/hooks/api/useMemoryApi";
import type { Agent, AgentMemoryEntry } from "@/types";
import { MEMORY_SOURCE_LABELS, MEMORY_TYPE_CONFIG } from "@/lib/constants";
import { MemoryTab } from "./MemoryTab";

// Every memory_type of the API type and every source the backend writes
// (backend/app/services/persistent_memory.py, agent_memory.py, the agent tools,
// assignments, style learning) has a label: a raw value never reaches the filter
// or the cell (UX round 1 on #9975, B1 and B2).
const MEMORY_TYPE_VALUES: AgentMemoryEntry["memory_type"][] = ["consolidated", "fact", "learned", "style", "preference", "state", "tradecraft"];
const BACKEND_SOURCES = ["chat", "compaction", "consolidation", "reconciliation", "assignment", "learning", "tool"];

const base = {
  agent_id: "agent-1",
  user_id: "user-1",
  memory_type: "state",
  source: "tool",
  updated_at: null,
  subject_key: "doc:X",
} as const;

const defaultEntries: AgentMemoryEntry[] = [
  { ...base, id: "final", content: "doc X: footer reads Final", created_at: "2026-10-11T20:05:00Z", superseded: false },
  {
    ...base,
    id: "draft",
    content: "doc X: footer reads Draft",
    created_at: "2026-10-11T19:00:00Z",
    superseded: true,
    superseded_by_id: "final",
  },
  { ...base, id: "fact", memory_type: "fact", subject_key: null, content: "The team ships on Thursdays.", created_at: "2026-10-10T08:00:00Z" },
];
let entries: AgentMemoryEntry[] = defaultEntries;
let listError = false;
/** What the list holds beyond the page returned; unset, the entries returned are all there is. */
let totalCount: ((params: MemoryListParams) => number) | null = null;
const toast = vi.fn();
vi.mock("@/components/ui/toast", async (original) => ({ ...(await original<object>()), useToast: () => ({ toast }) }));
const listCalls: MemoryListParams[] = [];
const refetch = vi.fn();

const idle = { mutate: vi.fn(), isPending: false };
const change = { mutate: vi.fn(), isPending: false };
vi.mock("@/hooks/api/useMemoryApi", () => ({
  useAgentMemories: (_id: string, params: MemoryListParams) => {
    listCalls.push(params);
    return listError
      ? { data: undefined, isLoading: false, isError: true, refetch }
      : { data: { entries: totalCount && (params.offset ?? 0) >= totalCount(params) ? [] : entries, total_count: totalCount?.(params) ?? entries.length }, isLoading: false, isError: false, refetch };
  },
  useSearchAgentMemory: () => ({ data: undefined, isFetching: false, isError: false, refetch }),
  useUpdateMemoryEntry: () => idle,
  useDeleteMemoryEntry: () => idle,
  useChangeAgentMemoryEntries: () => change,
  useClearAgentMemory: () => idle,
  useAgentMemoryHealth: () => ({ data: undefined }),
  useTriggerMemoryMaintenance: () => idle,
}));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: false }) }));
vi.mock("@/hooks/useAiDisabled", () => ({ useAiActionDisabled: () => false, useAiDisabledReason: () => null }));

const agent = { id: "agent-1", memory_persistent_enabled: true } as Agent;

function show(canManage = false, route = "/agents/agent-1/memory") {
  return renderWithProviders(
    <MemoryRouter initialEntries={[route]}>
      <MemoryTab agent={agent} canManage={canManage} />
    </MemoryRouter>,
  );
}
/** The table's own query: the one that asks for a page (the cards ask for one row). */
const tableCall = () => listCalls.filter((params) => params.limit !== 1).slice(-1)[0];

afterEach(() => {
  entries = defaultEntries;
  listError = false;
  totalCount = null;
  toast.mockReset();
  listCalls.length = 0;
  change.mutate.mockReset();
});

describe("MemoryTab", () => {
  it("names each entry's subject and marks the one that no longer holds", () => {
    show();

    expect(screen.getAllByText("doc:X")).toHaveLength(2);
    const rows = screen.getAllByTestId("memory-row");
    expect(rows).toHaveLength(3);
    expect(rows[1].textContent).toContain("doc X: footer reads Draft");
    expect(rows[1].textContent).toContain("Superseded");
    expect(rows[0].textContent).not.toContain("Superseded");
  });

  it("asks the API for the first page, newest first", () => {
    show();

    expect(tableCall()).toMatchObject({ sort: "date", direction: "desc", limit: 25, offset: 0 });
  });

  it("sends the URL's search, filters and sort to the API", () => {
    totalCount = () => 30;
    show(false, "/agents/agent-1/memory?mem_q=footer&mem_f_memory_type=state&mem_f_memory_type=fact&mem_f_state=current&mem_sort=memory_type:asc&mem_page=2");

    expect(tableCall()).toMatchObject({
      q: "footer",
      memory_type: ["state", "fact"],
      state: "current",
      sort: "type",
      direction: "asc",
      offset: 25,
    });
  });

  it("opens a row on the whole entry, rendered", () => {
    entries = [{ ...base, id: "long", subject_key: null, content: "First line\n\n**Second** paragraph", created_at: "2026-10-10T08:00:00Z" }];
    show();

    expect(screen.queryByText("Second")).toBeNull();
    fireEvent.click(screen.getByText("First line"));
    expect(screen.getByText("Second").tagName).toBe("STRONG");
  });

  it("opens a row from the keyboard", () => {
    entries = [{ ...base, id: "long", subject_key: null, content: "First line\n\n**Second** paragraph", created_at: "2026-10-10T08:00:00Z" }];
    show();

    const row = screen.getByTestId("memory-row");
    expect(row.getAttribute("aria-expanded")).toBe("false");
    fireEvent.keyDown(row, { key: "Enter" });
    expect(screen.getByText("Second").tagName).toBe("STRONG");
    expect(screen.getByTestId("memory-row").getAttribute("aria-expanded")).toBe("true");
  });

  it("labels every memory type and every source the backend writes", () => {
    for (const type of MEMORY_TYPE_VALUES) expect(MEMORY_TYPE_CONFIG[type]?.label, type).toBeTruthy();
    for (const source of BACKEND_SOURCES) expect(MEMORY_SOURCE_LABELS[source]?.label, source).toBeTruthy();
  });

  it("draws the table's error with Retry when the page fails", () => {
    listError = true;
    show();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalled();
  });

  it("offers edit and delete on each row to a manager", () => {
    show(true);

    expect(screen.getAllByRole("button", { name: "Edit memory" })).toHaveLength(3);
    expect(screen.getAllByRole("button", { name: "Delete memory" })).toHaveLength(3);
  });

  it("sends the URL's time range to the API", () => {
    show(false, "/agents/agent-1/memory?mem_df=2026-10-10&mem_dt=2026-10-11");

    expect(tableCall()).toMatchObject({
      created_from: new Date("2026-10-10T00:00:00").toISOString(),
      created_to: new Date("2026-10-11T23:59:59.999").toISOString(),
    });
  });
});

describe("MemoryTab bulk changes (#7124)", () => {
  const tick = (index: number) => fireEvent.click(within(screen.getAllByTestId("memory-row")[index]).getByRole("checkbox"));

  it("offers no selection to a reader", () => {
    show();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
  });

  it("offers Retire for a current entry and Restore for a superseded one", () => {
    show(true);

    tick(0);
    expect(screen.getByRole("button", { name: "Retire" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
    tick(0);
    tick(1);
    expect(screen.getByRole("button", { name: "Restore" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retire" })).toBeNull();
  });

  it("retires only the current entries of a mixed selection, with the reason, once confirmed", () => {
    show(true);
    tick(0);
    tick(1);
    tick(2);
    fireEvent.click(screen.getByRole("button", { name: "Retire" }));

    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("Retire 2 memory entries?");
    expect(change.mutate).not.toHaveBeenCalled();
    fireEvent.change(within(dialog).getByLabelText("Reason (optional)"), { target: { value: " unwanted run " } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Retire" }));
    expect(change.mutate.mock.calls[0][0]).toEqual({ action: "retire", entryIds: ["final", "fact"], reason: "unwanted run" });
  });

  it("changes nothing when the dialog is cancelled", () => {
    show(true);
    tick(0);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(change.mutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([true, false])("keeps focus in the tab after the selected rows leave (rows left: %s)", async (left) => {
    change.mutate.mockImplementation((_vars, { onSuccess }) => {
      // The list is read again before the change settles.
      entries = left ? defaultEntries.slice(1) : [];
      onSuccess({ action: "delete", dry_run: false, changed: ["final"], unchanged: [], retired_by_restore: [] });
    });
    show(true);
    tick(0);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(document.activeElement).not.toBe(document.body);
      expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
    });
    if (left) expect(document.activeElement).toBe(screen.getAllByTestId("memory-row")[0]);
  });

  it("goes back to the last page that has rows when the whole last page is deleted", async () => {
    totalCount = () => 28;
    change.mutate.mockImplementation((_vars, { onSuccess }) => {
      // Three rows on page 2 of 28: none is left there once the list is read again.
      totalCount = () => 25;
      onSuccess({ action: "delete", dry_run: false, changed: ["final", "draft", "fact"], unchanged: [], retired_by_restore: [] });
    });
    show(true, "/agents/agent-1/memory?mem_page=2");
    expect(tableCall()).toMatchObject({ offset: 25 });
    [0, 1, 2].forEach(tick);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(tableCall()).toMatchObject({ offset: 0 }));
    expect(screen.getAllByTestId("memory-row")).toHaveLength(3);
    expect(screen.queryByText(/it will accumulate persistent memories/)).toBeNull();
  });

  it("opens a link to a page past the end on the last page that has rows", async () => {
    totalCount = () => 60;
    show(true, "/agents/agent-1/memory?mem_page=9");
    await waitFor(() => expect(tableCall()).toMatchObject({ offset: 50 }));
  });

  it("says why each entry was left as it was", () => {
    entries = defaultEntries.map((entry) => ({ ...entry, superseded: true }));
    change.mutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({
        action: "restore",
        dry_run: false,
        changed: ["final"],
        unchanged: [
          { id: "draft", reason: "another entry of this call is restored on the same subject" },
          { id: "fact", reason: "not an entry of this agent's memory" },
        ],
        retired_by_restore: [],
      }),
    );
    show(true);
    [0, 1, 2].forEach(tick);
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Restore" }));

    expect(toast.mock.calls[0][0].description.split("\n")).toEqual([
      "1 entry not restored: another entry on the same subject was restored.",
      "1 entry not changed: no longer in this agent's memory.",
    ]);
  });

  it("has a sentence for every reason the API gives", () => {
    const source = readFileSync(resolve(process.cwd(), "../backend/app/services/memory_cleanup.py"), "utf8");
    // An id named twice in one call is the agent tool's case: a selection holds each entry once.
    const reasons = [...source.matchAll(/^_[A-Z_]+ = "(.+)"$/gm)].map((m) => m[1]).filter((why) => why !== "named twice in this call");
    expect(reasons.length).toBeGreaterThanOrEqual(4);
    show(true);
    tick(0);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    change.mutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({ action: "delete", dry_run: false, changed: [], unchanged: reasons.map((why) => ({ id: why, reason: why })), retired_by_restore: [] }),
    );
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

    const sentences = toast.mock.calls[0][0].description.split("\n");
    expect(sentences).toHaveLength(reasons.length);
    expect(sentences).not.toContain("1 entry not changed.");
  });

  it("gives focus back to the button pressed when the change fails, the selection kept", async () => {
    change.mutate.mockImplementation((_vars, { onError }) => onError(new Error("500")));
    show(true);
    tick(0);
    fireEvent.click(screen.getByRole("button", { name: "Retire" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Retire" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "Retire" }));
    });
  });

  it("moves focus to the first row after Clear", async () => {
    show(true);
    tick(0);
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getAllByTestId("memory-row")[0]));
  });
});

// A memory is written by the agent from what it read: a markdown link in it
// keeps its text and is followed only to a web address (`lib/safe-url.ts`).
describe("MemoryTab links", () => {
  const renderLink = (href: string) => {
    entries = [
      {
        ...base,
        id: "link",
        memory_type: "fact",
        subject_key: null,
        // An angle-bracket destination takes any character but `<` / `>`.
        content: `See [the runbook](<${href.replace(/[<>]/g, encodeURIComponent)}>) first.`,
        created_at: "2026-10-10T08:00:00Z",
      },
    ];
    const view = show();
    fireEvent.click(screen.getByTestId("memory-row"));
    return view;
  };
  const hrefs = (root: HTMLElement) => [...root.querySelectorAll("a")].map((a) => a.getAttribute("href"));

  it("links a web address", () => {
    const { container } = renderLink("https://wiki.example.com/runbook");
    expect(hrefs(container)).toEqual(["https://wiki.example.com/runbook"]);
    expect(screen.getByRole("link", { name: "the runbook" })).toBeTruthy();
  });

  it.each(HOSTILE_URLS)("keeps the text of a link to %s, without its target", (_label, url) => {
    const { container } = renderLink(url);
    expect(hrefs(container)).toEqual([]);
    expect(screen.getByText("the runbook").tagName).toBe("SPAN");
  });
});
