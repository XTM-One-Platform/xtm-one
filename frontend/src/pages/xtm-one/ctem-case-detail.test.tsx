// The case page /ctem/cases/:id renders what the API returns for the caller
// (#11613): a member the caller cannot see is a "Restricted" row in the same
// table, with no detail about it, and a case they see nothing of (404) is a
// not-found page, never an empty case.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { QueryClient } from "@tanstack/react-query";
import { renderWithProviders } from "@/testing/providers";
import { CTEM_CASE_LIST_KEY, ctemCaseMaxCvss, ctemCasePollInterval, type CtemCaseDeviceList } from "@/hooks/api/useCtemCasesApi";
import CtemCaseDetail from "./CtemCaseDetail";

const state = vi.hoisted(() => ({
  notFound: false,
  aggregatesRestricted: false,
  loading: false,
  waitingGate: false,
  noCvss: false,
  issuesCvss: true,
  factsUnread: 0,
  cvssVersion: null as string | null,
  cvssSource: null as string | null,
  noEpss: false,
  closed: false,
  disconnected: [] as string[],
  closedState: "resolved",
  resolutionKind: "closed_by_decision" as string | null,
  // The work card draws nothing here (no automation read); a stub stands in where its place on the page is checked (#2956).
  stubWorkCard: false,
  // The rows a check of the case leaves in the History (#7377).
  checkRows: [] as { to: string; reason: string }[],
  // What the API says of the device list when it serves no asset table (#6303).
  deviceList: undefined as CtemCaseDeviceList | undefined,
  dismissed: false,
  // How many signals a close set aside, as the event stores it (#7548).
  setAside: null as string | null,
}));

vi.mock("./ctem/CaseWorkCard", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./ctem/CaseWorkCard")>();
  return {
    ...actual,
    CaseWorkCard: (props: Parameters<typeof actual.CaseWorkCard>[0]) =>
      state.stubWorkCard ? <div data-testid="ctem-case-work" /> : actual.CaseWorkCard(props),
  };
});

// The case actions follow the CTEM decide right (#5130); the chat stays for everyone who reads the case.
const rights = vi.hoisted(() => ({ decide: true, configure: false }));
vi.mock("@/hooks/useCtemRights", () => ({ useCtemRights: () => rights }));
vi.mock("./ctem/CaseChatButton", () => ({ CaseChatButton: () => <button type="button" data-testid="ctem-case-chat">Chat</button> }));

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useMe: () => ({ data: { id: "u1", ctem_vertical: "cyber" } }),
  useUserDirectoryByIds: () => ({ data: [{ id: "u1", full_name: "Ada Lovelace", email: "ada@example.com" }] }),
}));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useUpdateCtemCase: () => ({ isPending: false, mutate: () => undefined }),
  useCtemCase: () =>
    state.loading
      ? { isLoading: true, isError: false, error: null, data: undefined, refetch: () => undefined }
      : state.notFound
      ? { isLoading: false, isError: true, error: { status: 404 }, data: undefined, refetch: () => undefined }
      : {
          isLoading: false,
          isError: false,
          error: null,
          refetch: () => undefined,
          data: {
            id: "c1",
            title: "Upgrade Apache HTTP Server to 2.4.62",
            remediation_kind: "version",
            product_label: "Apache HTTP Server",
            fixed_version: "2.4.62",
            state: state.closed ? state.closedState : state.waitingGate ? "waiting_decision" : "needs_attention",
            ...(state.closed ? { resolution_kind: state.resolutionKind, open_at_source_count: 2 } : {}),
            ...(state.waitingGate
              ? {
                  gates: [
                    {
                      key: "ctem.accept_risk",
                      phase: null,
                      status: "waiting",
                      asked_at: "2026-11-26T06:00:00Z",
                      asked_of: { type: "admins", name: null },
                      asked_by_agent: null,
                      deadline: null,
                      answered_at: null,
                      answered_by: null,
                      surface: null,
                      option: null,
                      comment: null,
                      reason: null,
                      passed_at: null,
                      wait_seconds: 600,
                      decision_id: null,
                      work_item_id: null,
                      decision_filed: false,
                    },
                  ],
                }
              : {}),
            state_since: null,
            owner_user_id: "u1",
            due_at: null,
            accepted_reason: null,
            accepted_until: null,
            priority: "high",
            priority_basis: "",
            issue_count: 3,
            open_issue_count: state.closed ? 0 : 3,
            ...(state.aggregatesRestricted
              ? {
                  restricted_count: 0,
                  members_without_details: 1,
                  aggregates_restricted: true,
                  aggregates_reason: "members_without_details",
                  asset_count: null,
                  primary_asset_count: null,
                  kev_count: null,
                  max_cvss: null,
                  max_epss: null,
                }
              : { restricted_count: 1, asset_count: 2, primary_asset_count: 1, kev_count: 1, max_cvss: state.noCvss ? null : 9.8, max_cvss_version: state.cvssVersion, max_cvss_source: state.cvssSource, max_epss: state.noEpss ? null : 0.94, members_facts_unread: state.factsUnread }),
            first_seen_at: null,
            device_list: state.deviceList,
            details_unavailable: [],
            sources_disconnected: state.disconnected,
            keys: [],
            issues: [
              { source: "opencti", external_id: "v1", open: true, name: "CVE-2024-0001", cve: "CVE-2024-0001", cvss: state.issuesCvss ? 9.8 : null, epss: 0.94, kev: true, assets: ["a"] },
              { source: "openaev", external_id: "f2", open: true, name: "CVE-2024-0002", cve: "CVE-2024-0002", cvss: state.issuesCvss ? 7.5 : null, epss: 0.1, kev: false, assets: ["b"] },
              { restricted: true },
            ],
            history: [
              { at: "2026-11-13T10:00:00Z", actor: "system", kind: "issue_added", issue: "Restricted", from: null, to: null, reason: null, evidence: null },
              ...state.checkRows.map((row) => ({
                at: "2026-11-13T11:00:00Z", actor: "system", actor_type: "system", kind: "case_check", issue: null, from: null, ...row,
                evidence: '{"read": false, "read_at": "2026-11-13T11:00:00+00:00", "source": "Scanner"}',
              })),
              ...(state.setAside
                ? [{ at: "2026-11-14T10:00:00Z", actor: "system", actor_type: "system", kind: "signals_set_aside", issue: null, from: "opencrq/no_source", to: state.setAside, reason: null, evidence: null }]
                : []),
              ...(state.dismissed
                ? [{ at: "2026-11-14T10:00:00Z", actor: "u1", actor_type: "person", kind: "state", issue: null, from: "new", to: "resolved", reason: "Test server, removed today.", evidence: null }]
                : []),
            ],
          },
        },
}));

function page(client?: QueryClient) {
  return renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/cases/c1"]}>
      <Routes>
        <Route path="/ctem/cases/:id" element={<CtemCaseDetail />} />
      </Routes>
    </MemoryRouter>,
    ...(client ? [client] : []),
  );
}

describe("CtemCaseDetail header actions by CTEM right (#5130)", () => {
  it("shows a CTEM decide member Accept risk, the next step and the More actions menu, with the chat", async () => {
    rights.decide = true;
    page();
    expect(await screen.findByRole("button", { name: "Accept risk" })).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-primary-action")).toBeInTheDocument();
    // The header draws the menu once per width (EntityHeaderMoreActions); one wrapper holds them.
    expect(within(screen.getByTestId("ctem-case-more-actions")).getAllByRole("button", { name: "More actions" }).length).toBeGreaterThan(0);
    expect(screen.getByTestId("ctem-case-chat")).toBeInTheDocument();
  });

  it("shows a CTEM viewer the chat alone: no Accept risk, no Start, no More actions, no next action", async () => {
    rights.decide = false;
    try {
      page();
      expect(await screen.findByTestId("ctem-case-chat")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Accept risk" })).toBeNull();
      expect(screen.queryByTestId("ctem-case-primary-action")).toBeNull();
      expect(screen.queryByTestId("ctem-case-more-actions")).toBeNull();
      expect(screen.queryByTestId("ctem-cases-single-assign")).toBeNull();
      expect(screen.queryByTestId("ctem-cases-single-due")).toBeNull();
    } finally {
      rights.decide = true;
    }
  });
});

describe("CtemCaseDetail with a module no longer connected (#7338)", () => {
  it("says the issues of the disconnected module stay as they were, and nothing did not answer", async () => {
    state.disconnected = ["openaev"];
    try {
      page();
      expect(await screen.findByTestId("ctem-case-sources-disconnected")).toHaveTextContent(
        "OpenAEV is no longer connected: the issues it reported stay as they were, without details.",
      );
      expect(screen.queryByText(/did not answer: details/)).toBeNull();
    } finally {
      state.disconnected = [];
    }
  });

  it("says nothing when every source is connected", async () => {
    page();
    await screen.findByTestId("ctem-case-chat");
    expect(screen.queryByTestId("ctem-case-sources-disconnected")).toBeNull();
  });
});

describe("CtemCaseDetail while its first device list is not there (#6303)", () => {
  it.each([
    ["pending", "Reading the devices of this case"],
    ["failed", "The devices of this case could not be read, trying again"],
  ] as const)("%s: draws the Assets card alone, never the old sections, and keeps Split", async (listState, said) => {
    const user = userEvent.setup();
    state.deviceList = { state: listState, as_of: null, failed_at: null };
    try {
      page();
      expect(screen.getByTestId("ctem-case-assets-pending")).toHaveTextContent(said);
      expect(screen.queryAllByTestId("ctem-case-issue-row")).toHaveLength(0);
      expect(screen.queryByText("Issues")).toBeNull();
      // The Issues table offered Split: without it, More actions does, and its dialog picks the issues.
      await user.click(within(screen.getByTestId("ctem-case-more-actions")).getAllByRole("button", { name: "More actions" })[0]);
      await user.click(await screen.findByRole("menuitem", { name: "Split into a new case" }));
      expect(within(await screen.findByRole("dialog")).getByText("Issues to move")).toBeInTheDocument();
    } finally {
      state.deviceList = undefined;
    }
  });
});

describe("CtemCaseDetail first paint (#1986)", () => {
  it("draws the header from the cached list row while the case is read", () => {
    state.loading = true;
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(CTEM_CASE_LIST_KEY, {
      vertical: "cyber",
      counts: {},
      cases: [{ id: "c1", title: "Upgrade Apache HTTP Server to 2.4.62", state: "new", priority: "high", owner_user_id: null }],
    });
    page(client);
    expect(screen.getByTestId("ctem-case-listed-header")).toBeInTheDocument();
    expect(screen.getByText("Upgrade Apache HTTP Server to 2.4.62")).toBeInTheDocument();
    state.loading = false;
  });

  it("keeps the page skeleton when the case is not in a cached list", () => {
    state.loading = true;
    page();
    expect(screen.queryByTestId("ctem-case-listed-header")).not.toBeInTheDocument();
    state.loading = false;
  });
});

describe("CtemCaseDetail restricted members (#11613)", () => {
  it("draws a hidden member as a Restricted row of the issues table, with no detail", () => {
    state.notFound = false;
    page();
    const rows = screen.getAllByTestId("ctem-case-issue-row");
    expect(rows).toHaveLength(3);
    const restricted = rows.find((r) => within(r).queryByTestId("ctem-case-restricted"));
    expect(restricted).toBeDefined();
    // The restricted row is a row of the same table: same cells, empty but for the word.
    expect(restricted!.querySelectorAll("td").length).toBe(rows[0].querySelectorAll("td").length);
    expect(restricted!.textContent).toBe("Restricted");
  });

  it("shows the visible issues", () => {
    state.notFound = false;
    page();
    expect(screen.getByText("CVE-2024-0001")).toBeInTheDocument();
  });

  it("draws no KEV, CVSS or assets tile when a member is read without details: unknown is no fact (#1931, #5128)", () => {
    state.notFound = false;
    state.aggregatesRestricted = true;
    page();
    expect(screen.queryByTestId("ctem-case-why-tile-kev")).not.toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-why-tile-assets")).not.toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-why-tile-epss")).not.toBeInTheDocument();
    state.aggregatesRestricted = false;
  });

  it("draws the waiting decisions once, above the work card (#2477 UX round 2, B1)", () => {
    state.notFound = false;
    state.waitingGate = true;
    page();
    expect(screen.getAllByTestId("ctem-case-waiting-gates")).toHaveLength(1);
    expect(screen.getAllByTestId("ctem-case-waiting-gate")).toHaveLength(1);
    state.waitingGate = false;
  });

  it.each([false, true])("draws Opened by above Worked by, waiting for a person: %s (#2956)", (waiting) => {
    state.notFound = false;
    state.waitingGate = waiting;
    state.stubWorkCard = true;
    page();
    const openedBy = screen.getByTestId("ctem-case-opened-by");
    const work = screen.getByTestId("ctem-case-work");
    expect(openedBy.compareDocumentPosition(work) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    state.waitingGate = false;
    state.stubWorkCard = false;
  });

  it("keeps Opened by and no work card on a closed case (#2956)", () => {
    state.notFound = false;
    state.closed = true;
    state.stubWorkCard = true;
    page();
    expect(screen.getByTestId("ctem-case-opened-by")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-work")).not.toBeInTheDocument();
    state.closed = false;
    state.stubWorkCard = false;
  });

  it("shows in the History table the reason a person gave for a move (#7345)", () => {
    state.notFound = false;
    state.dismissed = true;
    page();
    expect(screen.getByText("Changed the state to Resolved: Test server, removed today.")).toBeInTheDocument();
    state.dismissed = false;
  });

  it("draws a count of 1,000 or more compact in the History, exact in the tooltip, the dialog title and the CSV (UX round 1 on #7554, B1)", async () => {
    const saved: Blob[] = [];
    const create = vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => (saved.push(blob as Blob), "blob:csv"));
    const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const drawn = "Set aside the waiting signals of the same cause: 1.2K signals";
    const exact = "Set aside the waiting signals of the same cause: 1,234 signals";
    state.notFound = false;
    state.setAside = "1234";
    try {
      page();
      const trail = within(screen.getByTestId("ctem-audit-trail"));
      expect(trail.getByText(drawn)).toHaveAttribute("data-full-text", exact);
      fireEvent.click(trail.getByRole("button", { name: "Export CSV" }));
      await waitFor(() => expect(saved).toHaveLength(1));
      const csv = await saved[0].text();
      expect(csv).toContain(exact);
      expect(csv).not.toContain("1.2K");
      fireEvent.click(trail.getByRole("radio", { name: "Timeline" }));
      expect(trail.getByText(drawn)).toHaveAttribute("data-full-text", exact);
      fireEvent.click(trail.getByRole("button", { name: `Open the details of ${exact}` }));
      expect(await screen.findByRole("heading", { name: exact })).toBeInTheDocument();
    } finally {
      state.setAside = null;
      create.mockRestore();
      revoke.mockRestore();
    }
  });

  // #5128: the four-tile row (Open issues, KEV, Max CVSS, Assets) is gone; the why panel draws the case's facts with a value only.
  it("draws no tile row of its own on a closed case: the status chip says it is closed (#5128)", () => {
    state.notFound = false;
    state.closed = true;
    page();
    expect(screen.queryByText("Open at source")).not.toBeInTheDocument();
    expect(screen.queryByText("Open issues")).not.toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-attention-now")).toBeInTheDocument();
    state.closed = false;
  });

  it("draws no CVSS tile and never 'Not scored' when nothing carries a CVSS (#5128)", () => {
    state.notFound = false;
    state.noCvss = true;
    state.issuesCvss = false;
    page();
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).not.toBeInTheDocument();
    expect(screen.queryByText(/Not scored/)).not.toBeInTheDocument();
    state.noCvss = false;
    state.issuesCvss = true;
  });

  it("reads the CVSS tile from a visible issue when the case has no max_cvss, as the issues table does (#2645, #5128)", () => {
    state.notFound = false;
    state.noCvss = true;
    page();
    expect(screen.getByTestId("ctem-case-why-tile-cvss")).toHaveTextContent("9.8");
    state.noCvss = false;
  });

  it("names the CVSS version on the tile (#4442, #5128)", () => {
    state.notFound = false;
    state.cvssVersion = "4";
    state.cvssSource = "opencti";
    page();
    expect(screen.getByTestId("ctem-case-why-tile-cvss")).toHaveTextContent("(v4)");
    state.cvssVersion = null;
    state.cvssSource = null;
  });

  it("draws no CVSS tile when the CVE facts are unread for the reader, never a '-' (#2645, #5128)", () => {
    state.notFound = false;
    state.noCvss = true;
    state.issuesCvss = false;
    state.factsUnread = 4;
    page();
    expect(screen.queryByTestId("ctem-case-why-tile-cvss")).not.toBeInTheDocument();
    expect(screen.queryByText(/Not scored/)).not.toBeInTheDocument();
    state.noCvss = false;
    state.issuesCvss = true;
    state.factsUnread = 0;
  });

  it("keeps the scope subtitle when the case has a CVSS (#2630)", () => {
    state.notFound = false;
    page();
    expect(screen.queryByText("Not scored")).not.toBeInTheDocument();
  });

  it("answers a case the caller sees nothing of with the not-found page", () => {
    state.notFound = true;
    page();
    expect(screen.getByText("Case not found")).toBeInTheDocument();
  });
});

describe("the details of a check in the History (#7377)", () => {
  const ID = "8b6f1c2e-0f4a-4d5b-9c3d-1a2b3c4d5e6f";

  it.each([
    ["source_read", "Read the control at its source"],
    ["read", "Recorded what the check read"],
    ["failed", "The check failed"],
  ])("says the row's sentence for %s, never its stored record or an id", async (to, label) => {
    state.notFound = false;
    state.checkRows = [{ to, reason: `The scanner lists two devices (case ${ID}). Then get_ctem_case_assets answered.` }];
    try {
      page();
      fireEvent.click((await screen.findAllByText(label))[0]);
      const what = within(await screen.findByTestId("ctem-case-event-dialog")).getByTestId("ctem-case-event-what");
      expect(what).toHaveTextContent("The scanner lists two devices");
      expect(what).not.toHaveTextContent(ID);
      expect(what).not.toHaveTextContent("get_ctem_case_assets");
      expect(what).not.toHaveTextContent("read_at");
    } finally {
      state.checkRows = [];
    }
  });
});

describe("ctemCaseMaxCvss: the Max CVSS card agrees with the issues of the page (UX round 1 on #2645, B1)", () => {
  const open = (cvss: number | null) => ({ source: "opencti", external_id: `v${cvss}`, open: true, cvss });

  it("reads the case's own max_cvss first", () => {
    expect(ctemCaseMaxCvss({ max_cvss: 8.8, issues: [open(9.8)] })).toEqual({ value: 8.8, basis: "case" });
  });

  it("falls back to the highest CVSS of the open visible issues", () => {
    const closed = { source: "opencti", external_id: "c", open: false, cvss: 10 };
    expect(ctemCaseMaxCvss({ max_cvss: null, issues: [open(9.3), open(9.8), closed, { restricted: true }], members_facts_unread: 4 })).toEqual({
      value: 9.8,
      basis: "visible_issues",
    });
  });

  it("says unknown when facts are unread and no visible issue carries a CVSS", () => {
    expect(ctemCaseMaxCvss({ max_cvss: null, issues: [open(null)], members_facts_unread: 1 })).toEqual({ value: null, basis: "facts_unread" });
  });

  it("says not scored only with no visible CVSS and nothing unread", () => {
    expect(ctemCaseMaxCvss({ max_cvss: null, issues: [open(null)], members_facts_unread: 0 })).toEqual({ value: null, basis: "not_scored" });
    expect(ctemCaseMaxCvss({ max_cvss: null, issues: [] })).toEqual({ value: null, basis: "not_scored" });
  });

  it("keeps restricted aggregates unknown, never computed from the visible issues", () => {
    expect(ctemCaseMaxCvss({ max_cvss: null, aggregates_restricted: true, issues: [open(9.8)] })).toEqual({ value: null, basis: "restricted" });
  });
});

describe("ctemCasePollInterval: the CVSS written after the creation shows without a reload (#2630)", () => {
  const created = "2026-11-27T15:00:00Z";
  const at = (seconds: number) => Date.parse(created) + seconds * 1000;

  it("reads a fresh case without a CVSS again every 3 s", () => {
    expect(ctemCasePollInterval({ max_cvss: null, created_at: created }, "success", at(2))).toBe(3000);
  });

  it("stops once the CVSS is written", () => {
    expect(ctemCasePollInterval({ max_cvss: 8.8, created_at: created }, "success", at(5))).toBe(false);
  });

  it("stops two minutes after the creation: the case is then not scored", () => {
    expect(ctemCasePollInterval({ max_cvss: null, created_at: created }, "success", at(121))).toBe(false);
  });

  it("never polls a refused read, a case without a creation time or with restricted aggregates", () => {
    expect(ctemCasePollInterval({ max_cvss: null, created_at: created }, "error", at(2))).toBe(false);
    expect(ctemCasePollInterval({ max_cvss: null, created_at: null }, "success", at(2))).toBe(false);
    expect(ctemCasePollInterval({ max_cvss: null, created_at: created, aggregates_restricted: true }, "success", at(2))).toBe(false);
    expect(ctemCasePollInterval(undefined, "pending", at(2))).toBe(false);
  });
});
