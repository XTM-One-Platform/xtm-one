// The ticket chip of a case (CTEM-19-UI, #1032): the managed ticket, its sync
// state and sentence, and "No ticketing connected" when no target is declared.
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseTicket } from "@/hooks/api/useCtemCasesApi";
import { CaseTicketChip, CaseTicketRelinkNotice, caseTicket, relinkRefusal, ticketSyncSentence, ticketSyncState, ticketSyncView } from "./case-ticket";

const t = (id: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((s, [k, v]) => s.replace(`{${k}}`, String(v)), id);
const date = (iso: string) => iso.slice(0, 10);
const ago = () => "16 minutes ago";

const synced: CtemCaseTicket = {
  integration: "i-1",
  key: "SEC-12",
  url: "https://jira.example/browse/SEC-12",
  status: "in_progress",
  at: "2026-11-21T10:00:00+00:00",
  sync: { state: "in_sync", since: "2026-11-21T10:00:00+00:00", provider: "jira", external_status: "In Review" },
};

describe("caseTicket", () => {
  it("prefers the newest ticket the sync manages over a later hand-written reference", () => {
    const manual: CtemCaseTicket = { integration: "i-2", key: "OPS-1", url: null, status: "open", at: "2026-11-21T11:00:00+00:00" };
    expect(caseTicket([synced, manual])?.key).toBe("SEC-12");
    expect(caseTicket([manual])?.key).toBe("OPS-1");
    expect(caseTicket([])).toBeNull();
    expect(caseTicket(undefined)).toBeNull();
  });

  it("reads a reference without a sync record as linked", () => {
    expect(ticketSyncState({ ...synced, sync: undefined })).toBe("linked");
    expect(ticketSyncState(synced)).toBe("in_sync");
  });
});

describe("ticketSyncSentence", () => {
  it("says a read failed and when, with its fix in words from the fix code (#6227: never the overdue wording)", () => {
    const late = {
      ...synced,
      sync: {
        state: "out_of_date" as const,
        since: "2026-11-20T08:00:00+00:00",
        error: "ServiceNow did not answer to read INC0010234",
        fix: "check the ServiceNow credentials",
        fix_code: "check_servicenow_credentials",
      },
    };
    expect(ticketSyncView(late)).toBe("read_failed");
    expect(ticketSyncSentence(late, t, date, ago)).toBe("The last read of the ticket failed on 2026-11-20. Check the ServiceNow credentials.");
  });

  it("says a ticket read within the sync cycle was last read some minutes ago (#6227)", () => {
    expect(ticketSyncView(synced)).toBe("in_sync");
    expect(ticketSyncSentence({ ...synced, sync: { ...synced.sync!, external_status: undefined } }, t, date, ago)).toBe(
      "Last read 16 minutes ago.",
    );
  });

  it("says a ticket not read in a full sync cycle is late, not failed, with no fix (#6227)", () => {
    const overdue: CtemCaseTicket = { ...synced, sync: { state: "out_of_date", since: "2026-11-20T08:00:00+00:00", provider: "jira", read_overdue: true } };
    expect(ticketSyncView(overdue)).toBe("read_overdue");
    expect(ticketSyncSentence(overdue, t, date, ago)).toBe("Not read in a full sync cycle. Last read 16 minutes ago.");
  });

  it("says why a ticket read well no longer describes its case, after a late or a failed read (#6865)", () => {
    const outdated = (sync: Partial<NonNullable<CtemCaseTicket["sync"]>>): CtemCaseTicket => ({
      ...synced,
      sync: { state: "out_of_date", since: "2026-11-20T08:00:00+00:00", provider: "jira", description_outdated: "kept", ...sync },
    });
    expect(ticketSyncView(outdated({}))).toBe("description_outdated");
    expect(ticketSyncView(outdated({ read_overdue: true }))).toBe("read_overdue");
    expect(ticketSyncView(outdated({ error: "503" }))).toBe("read_failed");
    const kept = ticketSyncSentence(outdated({}), t, date, ago);
    expect(kept).toContain("no longer matches the case");
    expect(ticketSyncSentence(outdated({ description_outdated: "waiting" }), t, date, ago)).toContain("updated at an upcoming sync");
    expect(ticketSyncSentence(outdated({ description_outdated: "refused" }), t, date, ago)).toContain("refused the new description");
    expect(ticketSyncSentence(outdated({ description_outdated: "no_assets" }), t, date, ago)).toContain("lists no affected asset now");
    expect(ticketSyncSentence(outdated({ description_outdated: "a later code" }), t, date, ago)).toBe(kept);
  });

  it("says the sync failed and its fix, never the raw backend error or fix text", () => {
    const failed = {
      ...synced,
      sync: {
        state: "error" as const,
        error: "no Jira transition of SEC-1043 leads to in_progress",
        fix: "map a Jira status to this case status in the ticketing sync settings",
        fix_code: "map_jira_status",
      },
    };
    const sentence = ticketSyncSentence(failed, t, date);
    expect(sentence).toBe("The last sync failed. Map a Jira status to this case status in the ticketing sync settings.");
    expect(sentence).not.toContain("in_progress");
  });

  it("falls back to the generic fix for a record without a known fix code", () => {
    const older = { ...synced, sync: { state: "error" as const, error: "403 Forbidden", fix: "reconnect" } };
    expect(ticketSyncSentence(older, t, date)).toBe("The last sync failed. Check the ticketing integration in the settings.");
    const bare = { ...synced, sync: { state: "error" as const } };
    expect(ticketSyncSentence(bare, t, date)).toBe("The last sync failed.");
  });

  it("names the external status when in sync", () => {
    expect(ticketSyncSentence(synced, t, date, ago)).toBe("Last read 16 minutes ago, status in the ticketing system: In Review.");
  });
});

describe("CaseTicketChip", () => {
  it("draws the system, key and sync state of the managed ticket", () => {
    renderWithProviders(<CaseTicketChip tickets={[synced]} />);
    expect(screen.getByTestId("ctem-case-ticket")).toHaveAttribute("data-sync-state", "in_sync");
    expect(screen.getByTestId("ctem-case-ticket-link")).toHaveTextContent("Jira SEC-12");
  });

  it("draws a read overdue and a read failed apart, by word (#6227)", () => {
    const overdue: CtemCaseTicket = { ...synced, sync: { state: "out_of_date", since: "2026-11-20T08:00:00+00:00", provider: "jira", read_overdue: true } };
    const failed: CtemCaseTicket = {
      ...synced,
      sync: { state: "out_of_date", since: "2026-11-20T08:00:00+00:00", provider: "jira", error: "503", fix_code: "check_integration" },
    };
    const { unmount } = renderWithProviders(<CaseTicketChip tickets={[overdue]} />);
    expect(screen.getByTestId("ctem-case-ticket")).toHaveAttribute("data-sync-state", "read_overdue");
    expect(screen.getByTestId("ctem-case-ticket-sync")).toHaveTextContent("Read overdue");
    unmount();
    renderWithProviders(<CaseTicketChip tickets={[failed]} />);
    expect(screen.getByTestId("ctem-case-ticket")).toHaveAttribute("data-sync-state", "read_failed");
    expect(screen.getByTestId("ctem-case-ticket-sync")).toHaveTextContent("Read failed");
  });

  it("draws an outdated description by its own word (#6865)", () => {
    const outdated: CtemCaseTicket = { ...synced, sync: { state: "out_of_date", provider: "jira", description_outdated: "kept" } };
    renderWithProviders(<CaseTicketChip tickets={[outdated]} />);
    expect(screen.getByTestId("ctem-case-ticket")).toHaveAttribute("data-sync-state", "description_outdated");
    expect(screen.getByTestId("ctem-case-ticket-sync")).toHaveTextContent("Description outdated");
  });

  it("words the fix in the reader's language on the sync chip (fr)", async () => {
    const failed: CtemCaseTicket = {
      ...synced,
      sync: {
        state: "error",
        provider: "jira",
        error: "no Jira transition of SEC-1043 leads to in_progress",
        fix: "map a Jira status to this case status in the ticketing sync settings",
        fix_code: "map_jira_status",
      },
    };
    renderWithProviders(<CaseTicketChip tickets={[failed]} />, { locale: "fr" });
    screen.getByTestId("ctem-case-ticket-sync").focus();
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("La dernière synchronisation a échoué. Associez un statut Jira");
    expect(tip.textContent).not.toContain("in_progress");
    expect(tip.textContent).not.toContain("map a Jira status");
  });

  it("draws no anchor in compact mode (inside a card link)", () => {
    renderWithProviders(<CaseTicketChip tickets={[synced]} compact />);
    expect(screen.queryByTestId("ctem-case-ticket-link")).toBeNull();
    expect(screen.getByTestId("ctem-case-ticket")).toHaveTextContent("Jira SEC-12");
  });

  it("says no ticketing is connected, with the settings link, only when asked", () => {
    const ticketing = { connected: false, reason: "No ticketing connected", settings: "/ctem/cases/configuration/response?card=ticketing" };
    const { unmount } = renderWithProviders(
      <MemoryRouter>
        <CaseTicketChip tickets={[]} ticketing={ticketing} showNotConnected />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-ticket-none")).toHaveTextContent("No ticketing connected");
    unmount();
    renderWithProviders(<CaseTicketChip tickets={[]} ticketing={ticketing} />);
    expect(screen.queryByTestId("ctem-case-ticket-none")).toBeNull();
  });

  it("says a failed creation is not created yet, with its fix and next attempt, never an empty key (#2888)", () => {
    const pending: CtemCaseTicket = {
      integration: "i-1",
      key: "",
      url: null,
      status: "open",
      at: "2026-11-21T10:00:00+00:00",
      sync: {
        state: "error",
        provider: "jira",
        error: "Jira refused create: project",
        fix: "fix the project",
        fix_code: "fix_ticketing_project",
        pending_create: true,
        attempts: 1,
        next_retry_at: "2026-11-21T10:05:00+00:00",
      },
    };
    expect(caseTicket([pending])?.sync?.pending_create).toBe(true);
    expect(ticketSyncSentence(pending, t, date)).toMatch(/^The ticket could not be created\. Next attempt on 2026-11-21\. /);
    renderWithProviders(<CaseTicketChip tickets={[pending]} />);
    expect(screen.getByTestId("ctem-case-ticket")).toHaveAttribute("data-sync-state", "error");
    expect(screen.getByTestId("ctem-case-ticket")).toHaveTextContent("Jira ticket not created yet");
    expect(screen.queryByTestId("ctem-case-ticket-link")).toBeNull();
  });

  it("shows the priority the ticketing system holds, and nothing when it names none (#3079)", () => {
    const prioritized: CtemCaseTicket = { ...synced, sync: { ...synced.sync!, priority: "Highest" } };
    const { unmount } = renderWithProviders(<CaseTicketChip tickets={[prioritized]} />);
    expect(screen.getByTestId("ctem-case-ticket-priority")).toHaveTextContent("Priority: Highest");
    unmount();
    renderWithProviders(<CaseTicketChip tickets={[synced]} />);
    expect(screen.queryByTestId("ctem-case-ticket-priority")).toBeNull();
  });

  it("offers Relink and Create a new ticket on the case page when the ticket is gone, in provider-neutral words (#3174)", () => {
    const gone: CtemCaseTicket = {
      ...synced,
      sync: { state: "out_of_date", provider: "jira", fix: "relink", fix_code: "relink_case", since: "2026-11-20T08:00:00+00:00" },
    };
    expect(ticketSyncSentence(gone, t, date)).toBe(
      "The last read of the ticket failed on 2026-11-20. The ticket no longer exists in the ticketing system: relink the case to an existing ticket or create a new one.",
    );
    const { unmount } = renderWithProviders(<CaseTicketRelinkNotice tickets={[gone]} caseId="c-1" caseOpen />);
    // The reason is visible text, the field has a visible label (UX round 1 on #3180, B2 and B3).
    expect(screen.getByTestId("ctem-case-ticket-relink")).toHaveTextContent("The ticket no longer exists in the ticketing system");
    expect(screen.getByLabelText("Existing ticket key")).toHaveAttribute("id", "ctem-case-ticket-relink-key");
    expect(screen.getByTestId("ctem-case-ticket-relink-submit")).toBeDisabled();
    expect(screen.getByTestId("ctem-case-ticket-recreate")).toBeEnabled();
    // The field and its buttons share one row, centred on the input box (UX round 2 on #3180, B2).
    const row = screen.getByTestId("ctem-case-ticket-relink-row");
    expect(row).toContainElement(screen.getByLabelText("Existing ticket key"));
    expect(row).toContainElement(screen.getByTestId("ctem-case-ticket-relink-submit"));
    expect(row).toContainElement(screen.getByTestId("ctem-case-ticket-recreate"));
    unmount();
    // A closed case links an existing ticket only (A1).
    const closed = renderWithProviders(<CaseTicketRelinkNotice tickets={[gone]} caseId="c-1" caseOpen={false} />);
    expect(screen.getByTestId("ctem-case-ticket-recreate")).toBeDisabled();
    expect(screen.getByTestId("ctem-case-ticket-recreate-why")).toBeInTheDocument();
    closed.unmount();
    // The header chip holds no form control (B4), and a healthy ticket draws no notice.
    renderWithProviders(<CaseTicketChip tickets={[gone]} />);
    expect(screen.queryByTestId("ctem-case-ticket-relink")).toBeNull();
    renderWithProviders(<CaseTicketRelinkNotice tickets={[synced]} caseId="c-1" caseOpen />);
    expect(screen.queryByTestId("ctem-case-ticket-relink")).toBeNull();
  });

  it("words a refused relink by its code, never the backend's note (#3174, B1)", () => {
    const refused = Object.assign(new Error("SEC-99 could not be read: the case keeps its ticket"), {
      status: 422,
      detail: { code: "key_unreadable", message: "SEC-99 could not be read: the case keeps its ticket" },
    });
    expect(relinkRefusal(refused, t)).toBe("This key could not be read in the ticketing system. Check the key and try again.");
    expect(relinkRefusal(Object.assign(new Error("x"), { detail: { code: "other" } }), t)).toBe("The ticket could not be relinked. Try again.");
    expect(relinkRefusal(new Error("raw"), t)).toBe("The ticket could not be relinked. Try again.");
  });

  it("never shows a retired ticket as the case's ticket (#3174)", () => {
    const retired: CtemCaseTicket = { ...synced, key: "SEC-1", sync: { ...synced.sync!, retired_at: "2026-11-22T10:00:00+00:00" } };
    expect(caseTicket([retired, synced])?.key).toBe("SEC-12");
    expect(caseTicket([synced, retired])?.key).toBe("SEC-12");
    expect(caseTicket([retired])).toBeNull();
  });

  it("draws nothing for a case with no ticket when ticketing is connected", () => {
    renderWithProviders(<CaseTicketChip tickets={[]} ticketing={{ connected: true, settings: "/s" }} showNotConnected />);
    expect(screen.queryByTestId("ctem-case-ticket")).toBeNull();
    expect(screen.queryByTestId("ctem-case-ticket-none")).toBeNull();
  });
});
