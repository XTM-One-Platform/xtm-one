// The Adoption view of the agent Observability tab: its figures, the ranked users, who is not
// using the agent, and the window kept in the URL.

import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { Agent, AgentAdoption, AgentAdoptionUser } from "@/types";
import { ObservabilityTab } from "./ObservabilityTab";
import { isObservabilityView } from "./tabs";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

// The view row publishes its tabs to the command palette, which these tests do not mount.
vi.mock("@/lib/commands/CommandsProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/commands/CommandsProvider")>()),
  useCommandSections: () => {},
}));

function user(name: string, messages: number, conversations: number): AgentAdoptionUser {
  return {
    user_id: `id-${name}`,
    name,
    email: `${name.toLowerCase()}@example.com`,
    is_active: true,
    messages,
    conversations,
    feedback_positive: 1,
    feedback_negative: 0,
    last_active_at: "2026-12-06T10:00:00Z",
    first_seen_at: "2026-11-20T10:00:00Z",
  };
}

const ANN = user("Ann", 40, 4);
const BOB = user("Bob", 3, 1);

const ADOPTION: AgentAdoption = {
  period_start: "2026-11-08T00:00:00Z",
  period_end: "2026-12-08T00:00:00Z",
  audience_scope: "shared",
  users_with_access: 8,
  active_users: 2,
  prev_active_users: 1,
  active_users_change: 1,
  new_users: 1,
  lapsed_users: 2,
  lifetime_users: 4,
  adoption_rate: 0.25,
  inactive_users_count: 6,
  inactive_users: [
    { user_id: "id-cara", name: "Cara", email: null, last_active_at: "2026-10-01T09:00:00Z" },
    { user_id: "id-dan", name: "Dan", email: null, last_active_at: null },
  ],
  messages: 43,
  prev_messages: 20,
  messages_change: 1.15,
  anonymous_messages: 0,
  conversations: 5,
  prev_conversations: 2,
  avg_messages_per_user: 21.5,
  feedback_positive: 3,
  feedback_negative: 1,
  feedback_comments: 2,
  satisfaction_rate: 0.75,
  feedback_rate: 0.09,
  agentic_executions: 41,
  agentic_executions_since: "2026-11-01",
  top_users: [ANN, BOB],
  least_active_users: [BOB, ANN],
  users: [ANN, BOB],
  users_total: 2,
  channels: [{ channel: "web", messages: 43, conversations: 5, users: 2 }],
  daily: [
    { date: "2026-12-06", active_users: 2, messages: 30 },
    { date: "2026-12-07", active_users: 1, messages: 13 },
  ],
};

const LARGE_USER = user("Eve", 1_234_567, 12_345);
const LARGE: AgentAdoption = {
  ...ADOPTION,
  users_with_access: 2_345,
  lapsed_users: 1_111,
  inactive_users_count: 3_456,
  conversations: 13_441,
  anonymous_messages: 4_567,
  feedback_positive: 5_000,
  feedback_negative: 678,
  top_users: [LARGE_USER],
  least_active_users: [],
  users: [LARGE_USER],
  users_total: 1,
  channels: [{ channel: "web", messages: 921, conversations: 5, users: 1_086 }],
};

function mockApi(adoption: AgentAdoption = ADOPTION, summary = { total_cost: 4, trace_count: 8 }) {
  vi.mocked(api.get).mockImplementation((url: string) => {
    if (url.includes("/adoption?")) return Promise.resolve(adoption);
    if (url.startsWith("/traces/analytics/summary")) return Promise.resolve(summary);
    return Promise.resolve({ items: [], total: 0, series: [] });
  });
}

function renderAt(path: string, section?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  return renderWithProviders(
    <MemoryRouter initialEntries={[path]}>
      <ObservabilityTab agent={{ id: "agent-1" } as Agent} section={section} />
    </MemoryRouter>,
    { client },
  );
}

describe("AdoptionTab", () => {
  it("shows the adoption figures, the ranked users and who is not using the agent", async () => {
    mockApi();
    renderAt("/agents/agent-1/observability/adoption", "adoption");

    expect(await screen.findByText("Adoption rate")).toBeTruthy();
    expect(screen.getByText("25%")).toBeTruthy();
    expect(screen.getByText("75%")).toBeTruthy();
    expect(screen.getByText("of 8 with access")).toBeTruthy();
    // $4 over 8 requests.
    expect(screen.getByText("$0.50")).toBeTruthy();

    const notUsing = screen.getByTestId("adoption-not-using");
    expect(within(notUsing).getByText("Cara")).toBeTruthy();
    expect(within(notUsing).getByText("Never used")).toBeTruthy();
    expect(screen.getByText("And 4 more.")).toBeTruthy();

    expect(vi.mocked(api.get).mock.calls.some(([url]) => url === "/agents/agent-1/adoption?period=30d")).toBe(true);
  });

  it("writes every count of 1,000 or more compact and names it whole on keyboard focus", async () => {
    mockApi(LARGE, { total_cost: 1_234.5, trace_count: 9_876 });
    renderAt("/agents/agent-1/observability/adoption", "adoption");
    await screen.findByText("Adoption rate");

    const figures: [string, string][] = [
      ["12.3K conversations", "12,345 conversations"],
      ["1.2M messages", "1,234,567 messages"],
      ["1.1K users", "1,086 users"],
      ["13.4K conversations", "13,441 conversations"],
      ["of 2.3K with access", "of 2,345 with access"],
      ["1.1K stopped using it", "1,111 stopped using it"],
      ["Plus 4.6K anonymous messages", "Plus 4,567 anonymous messages"],
      ["5.7K ratings, 2 comments", "5,678 ratings, 2 comments"],
      ["$1.2K over 9.9K requests", "$1,234.50 over 9,876 requests"],
      ["3.5K people with access have not used it in this window.", "3,456 people with access have not used it in this window."],
      ["And 3.5K more.", "And 3,454 more."],
    ];
    for (const [shown, whole] of figures) {
      const stop = screen.getByText(shown).closest<HTMLElement>("[tabindex='0']");
      act(() => stop?.focus());
      await vi.waitFor(() => expect(screen.getAllByRole("tooltip")[0].textContent).toContain(whole));
    }
  });

  it("gives the users table its exact counts", async () => {
    mockApi(LARGE);
    renderAt("/agents/agent-1/observability/adoption", "adoption");

    expect((await screen.findByTitle("1,234,567")).textContent).toBe("1.2M");
    expect(screen.getByTitle("12,345").textContent).toBe("12.3K");
  });

  it("asks for the window picked in the period switch", async () => {
    mockApi();
    renderAt("/agents/agent-1/observability/adoption", "adoption");
    await screen.findByText("Adoption rate");

    fireEvent.click(within(screen.getByTestId("adoption-period")).getByText("7D"));

    await vi.waitFor(() =>
      expect(vi.mocked(api.get).mock.calls.some(([url]) => url === "/agents/agent-1/adoption?period=7d")).toBe(true),
    );
  });

  it("keeps the Performance view at the tab's own address", async () => {
    mockApi();
    renderAt("/agents/agent-1/observability");

    expect(await screen.findByText("Traces (7d)")).toBeTruthy();
    expect(screen.getByRole("tab", { name: /Adoption/ })).toBeTruthy();
    expect(vi.mocked(api.get).mock.calls.some(([url]) => String(url).includes("/adoption?"))).toBe(false);
  });

  it("knows the Observability views and refuses any other segment", () => {
    expect(isObservabilityView(undefined)).toBe(true);
    expect(isObservabilityView("adoption")).toBe(true);
    expect(isObservabilityView("records")).toBe(false);
  });
});
