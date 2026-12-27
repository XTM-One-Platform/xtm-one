// SPDX-License-Identifier: Apache-2.0

// CTEM > Cases > Accepted risks (#6744): what the list asks the server, what a dialog says before it is confirmed,
// who sees the actions, and where the old links land.

import { QueryClient } from "@tanstack/react-query";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { acceptedRisksParams, type AcceptedRisk, type AcceptedRiskDetail, type AcceptedRiskImpact } from "@/hooks/api/useCtemAcceptedRisksApi";
import { api } from "@/lib/api";
import { ACCEPTED_RISKS_PATH } from "@/lib/organization-profile-tabs";
import { renderWithProviders } from "@/testing/providers";
import CtemAcceptedRiskDetail from "./CtemAcceptedRiskDetail";
import CtemAcceptedRisks from "./CtemAcceptedRisks";
import CtemCasesConfiguration, { RetiredRiskRedirect } from "./CtemCasesConfiguration";
import { remediationCaseId } from "./ctem/case-acceptance";
import { RISK_VALUE_LABEL, daysLeft, flagValue, readRiskGroup, readRiskScope, riskViewParam } from "./ctem/accepted-risks-model";

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, isLoading: false }) }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const patch = vi.mocked(api.patch);
const ME = "11111111-1111-4111-8111-111111111111";
const ID = "22222222-2222-4222-8222-222222222222";
const CASE = "33333333-3333-4333-8333-333333333333";

const RISK: AcceptedRisk = {
  id: ID,
  title: "Library flaw on two devices",
  cves: ["CVE-2026-10001"],
  subjects: [],
  products: ["Example Library"],
  covers: { kind: "devices", count: 2, names: ["srv-a", "srv-b"] },
  priority: "P2",
  known_exploited: false,
  cvss: 7.5,
  epss: 0.02,
  accepted_by: { id: ME, name: "Ada" },
  accepted_at: "2026-12-01T10:00:00Z",
  accepted_via: "card",
  decision_item_id: null,
  owner: { id: null, name: "Platform team" },
  reason: "Not reachable",
  reason_source: "person",
  expires_at: "2099-03-01T23:59:59Z",
  status: "active",
  ending_soon: false,
  ended_at: null,
  end_reason: null,
  origin: "case",
  case: { id: CASE, title: "Patch the library", state: "accepted_risk" },
  reported: "yes",
  reported_open: 1,
  reported_total: 2,
  signals_held: 3,
  changed_by: "person",
  updated_at: "2026-12-01T10:00:00Z",
  can_change: true,
};
const DETAIL: AcceptedRiskDetail = {
  ...RISK,
  items: [{ cves: ["CVE-2026-10001"], names: ["srv-a", "srv-b"], where: "devices", reported_open: null, reported_total: null }],
  history: [{ at: "2026-12-01T10:00:00Z", actor_name: "Ada", change: "created", reason: "Not reachable" }],
  to_confirm: [],
  revision: "r1",
  sources_read_at: "2026-12-26T10:00:00Z",
};
const IMPACT: AcceptedRiskImpact = { held: 3, judged_again: 3, reaches: 0, reaches_cases: 0, more: false, reaches_more: false, reopens_case_id: CASE, widens: false };

let detail: AcceptedRiskDetail;
let listed: AcceptedRisk[];

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  detail = DETAIL;
  listed = [RISK];
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/auth/me")) return { id: ME, full_name: "Ada" };
    if (path.startsWith(`/ctem-accepted-risks/${ID}/signals`)) {
      return { items: [{ id: "s1", subject_kind: "flaw", subject_ref: "CVE-2026-10001", last_seen_at: null }], total: detail.signals_held };
    }
    if (path.startsWith(`/ctem-accepted-risks/${ID}`)) return detail;
    if (path.startsWith("/ctem-accepted-risks?")) {
      return {
        items: listed, total: listed.length, hidden: 2, can_add: true, sources_read_at: null,
        counts: { active: listed.length, ending_soon: 0, ended: 0, all: listed.length },
        facets: { accepted_by: [{ value: ME, label: "Ada", count: 1 }], ends: [{ value: "none", label: "none", count: 0 }] },
      };
    }
    return [];
  });
  post.mockResolvedValue(IMPACT);
});

function Probe() {
  const location = useLocation();
  return <span data-testid="at">{location.pathname + location.search}</span>;
}

function open(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, throwOnError: true }, mutations: { retry: false } } });
  return renderWithProviders(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/ctem/cases/configuration/:tab?" element={<CtemCasesConfiguration />} />
        <Route path="/settings/organization/profile/risk" element={<RetiredRiskRedirect />} />
        <Route path={ACCEPTED_RISKS_PATH} element={<CtemAcceptedRisks />} />
        <Route path={`${ACCEPTED_RISKS_PATH}/:id`} element={<CtemAcceptedRiskDetail />} />
      </Routes>
      <Probe />
    </MemoryRouter>,
    client,
  );
}

const listReads = () => get.mock.calls.map(([path]) => path).filter((path) => path.startsWith("/ctem-accepted-risks?"));

describe("the state of the list", () => {
  it("reads an unknown scope or group as the default, and keeps the page number out of a saved view", () => {
    expect([readRiskScope("nope"), readRiskScope("ended")]).toEqual(["active", "ended"]);
    expect([readRiskGroup(null), readRiskGroup("month")]).toEqual(["none", "month"]);
    expect(["ar_scope", "ar_f_ends", "ar_page", "c_sort"].map(riskViewParam)).toEqual([true, true, false, false]);
  });

  it("sends every filter under its own name", () => {
    const table = { filters: { ends: ["30"], accepted_by: [ME] }, search: " libra ", sort: { key: "expires_at", direction: "asc" as const } };
    expect(acceptedRisksParams({ scope: "active", group: "month", table })).toBe(
      `scope=active&group=month&search=libra&sort=expires_at&order=asc&ends=30&accepted_by=${ME}`,
    );
  });

  it("files a flag nobody read under Not known", () => {
    expect([true, false, null].map((flag) => RISK_VALUE_LABEL.known_exploited[flagValue(flag)])).toEqual(["Yes", "No", "Not known"]);
  });

  it("counts whole days left, never below zero", () => {
    const now = Date.parse("2026-12-27T00:00:00Z");
    expect([daysLeft("2026-12-29T23:59:59Z", now), daysLeft("2026-12-01T00:00:00Z", now)]).toEqual([2, 0]);
  });

  it("finds the case a remediation decision is about", () => {
    expect(remediationCaseId(`ctem:remediation:${CASE}`)).toBe(CASE);
    expect(remediationCaseId("ctem:review:x")).toBeNull();
  });
});

describe("the list", () => {
  it("opens the active risks, the first to end first, and says how many are hidden", async () => {
    open(ACCEPTED_RISKS_PATH);
    expect(await screen.findByText(RISK.title)).toBeTruthy();
    expect(listReads()[0]).toContain("scope=active&sort=expires_at&order=asc");
    expect(screen.getByTestId("ctem-accepted-risks-hidden").textContent).toBe("2 hidden risks");
    expect(screen.getByTestId("ctem-accepted-risks-add")).toBeTruthy();
  });

  it("opens the filters of a pasted link, the one of the notice included", async () => {
    open(`${ACCEPTED_RISKS_PATH}?ar_f_ends=30&ar_f_accepted_by=${ME}`);
    await screen.findByText(RISK.title);
    expect(listReads()[0]).toMatch(/ends=30/);
    expect(listReads()[0]).toMatch(new RegExp(`accepted_by=${ME}`));
  });

  it("sets a filter from a toggle, in the URL", async () => {
    open(ACCEPTED_RISKS_PATH);
    await screen.findByText(RISK.title);
    fireEvent.click(within(screen.getByTestId("ctem-accepted-risks-toggles")).getByText("No end date"));
    await waitFor(() => expect(screen.getByTestId("at").textContent).toContain("ar_f_ends=none"));
    await waitFor(() => expect(listReads().some((path) => path.includes("ends=none"))).toBe(true));
  });

  it.each([
    [0, /^On .* the signals held are judged again\.$/],
    [1, /^On .*, 1 case reopens as New and the signals held are judged again\.$/],
    [2, /^On .*, 2 cases reopen as New and the signals held are judged again\.$/],
  ])("promises a reopened case on a new end date only for the risks that have one: %i", async (cases, sentence) => {
    listed = [RISK, { ...RISK, id: CASE, title: "Another risk" }];
    post.mockResolvedValue({ changes: 2, refused: [], held: 0, judged_again: 0, more: false, reopens: 0, cases, widens: true });
    open(ACCEPTED_RISKS_PATH);
    await screen.findByText(RISK.title);
    fireEvent.click(screen.getAllByRole("checkbox")[0]);
    fireEvent.click(await screen.findByTestId("ctem-accepted-risks-bulk-date"));
    expect(await within(await screen.findByTestId("ctem-accepted-risk-dialog")).findByText(sentence)).toBeTruthy();
  });
});

describe("one accepted risk", () => {
  it("says who, where, until when and what happens then, and that it is not known whether an item is still reported", async () => {
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    expect(await screen.findByText(/Accepted by: Ada\. Where: 2 devices\. On .* the case reopens as New/)).toBeTruthy();
    expect(within(screen.getByTestId("ctem-accepted-risk-item")).getByText("Not known")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Patch the library" }).getAttribute("href")).toBe(`/ctem/cases/${CASE}`);
  });

  it.each([[true, "Yes"], [false, "No"], [null, "Not known"]] as const)("says whether the flaw is known exploited, never no when it was not read: %s", async (known_exploited, said) => {
    detail = { ...DETAIL, known_exploited };
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    const label = await within(await screen.findByTestId("ctem-accepted-risk-decision")).findByText("Known exploited");
    expect(label.closest('[data-slot="settings-read-field"]')?.textContent).toBe(`Known exploited${said}`);
  });

  it("shows what ending it does before it is confirmed, and sends the revision that was read", async () => {
    patch.mockResolvedValue({ ...DETAIL, status: "ended", impact: IMPACT });
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    fireEvent.click(await screen.findByTestId("ctem-accepted-risk-end"));
    const dialog = await screen.findByTestId("ctem-accepted-risk-dialog");
    expect(await within(dialog).findByText("The case reopens as New.")).toBeTruthy();
    expect(within(dialog).getByText("3 signals held are judged again: other cases may open.")).toBeTruthy();
    const confirm = within(dialog).getByTestId("ctem-accepted-risk-confirm") as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Patched" } });
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    await waitFor(() => expect(patch).toHaveBeenCalledWith(`/ctem-accepted-risks/${ID}`, { end: true, why: "Patched", revision: "r1" }));
  });

  it("lists the signals held by page from the server, the count compacted in the title", async () => {
    detail = { ...DETAIL, signals_held: 1204 };
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    const section = within(await screen.findByTestId("ctem-accepted-risk-signals"));
    expect(section.getByText("Signals held now (1.2K)").getAttribute("tabindex")).toBe("0");
    const row = await section.findByTestId("ctem-accepted-risk-signal");
    expect(within(row).getByRole("link").getAttribute("href")).toContain("s1");
    fireEvent.change(section.getByRole("searchbox"), { target: { value: "libra" } });
    const read = (part: string) => get.mock.calls.some(([path]) => path.startsWith(`/ctem-accepted-risks/${ID}/signals?`) && path.includes(part));
    expect(read("offset=0&limit=10&sort=last_seen_at&order=desc")).toBe(true);
    await waitFor(() => expect(read("search=libra")).toBe(true));
  });

  it.each([
    [{ held: 1204, judged_again: 1204 }, "1.2K signals held are judged again: other cases may open."],
    [{ held: 1204, judged_again: 500, more: true }, "At least 500 signals held are judged again: other cases may open."],
    [{ held: 1204, judged_again: 0, more: true }, "Too many signals are held to compare them all: some may be judged again."],
    [{ held: 3, judged_again: 0 }, "No signal held is judged again."],
    [{ held: 0, judged_again: 0 }, "No signal is held now."],
  ])("says what ending it does to its signals: %o", async (figures, sentence) => {
    detail = { ...DETAIL, signals_held: figures.held };
    post.mockResolvedValue({ ...IMPACT, ...figures });
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    fireEvent.click(await screen.findByTestId("ctem-accepted-risk-end"));
    expect(await within(await screen.findByTestId("ctem-accepted-risk-dialog")).findByText(sentence)).toBeTruthy();
  });

  it.each([
    ["end", {}, "No case reopens. 3 signals held are judged again: other cases may open."],
    ["end", { held: 1204, judged_again: 1204 }, "No case reopens. 1.2K signals held are judged again: other cases may open."],
    ["covers", { judged_again: 1 }, "1 signal held is judged again: another case may open."],
  ])("says what was done to the signals once it is saved: %s %o", async (kind, figures, sentence) => {
    const done = { ...IMPACT, reopens_case_id: null, ...figures };
    detail = { ...DETAIL, origin: "direct", case: null };
    post.mockResolvedValue(done);
    patch.mockResolvedValue({ ...detail, impact: done });
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    if (kind === "end") {
      fireEvent.click(await screen.findByTestId("ctem-accepted-risk-end"));
    } else {
      fireEvent.pointerDown((await screen.findAllByRole("button", { name: "More actions" }))[0], { button: 0, ctrlKey: false });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Change what it covers" }));
    }
    const dialog = within(await screen.findByTestId("ctem-accepted-risk-dialog"));
    if (kind === "covers") {
      fireEvent.click(dialog.getByRole("combobox", { name: "Devices, assets or groups to remove" }));
      fireEvent.click(await screen.findByRole("option", { name: "srv-b" }));
    }
    fireEvent.change(dialog.getByLabelText(/Why this change/), { target: { value: "Patched" } });
    await waitFor(() => expect((dialog.getByTestId("ctem-accepted-risk-confirm") as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(dialog.getByTestId("ctem-accepted-risk-confirm"));
    expect(await screen.findByText(sentence)).toBeTruthy();
  });

  it("tells the second of two people that nothing was saved", async () => {
    patch.mockRejectedValue(Object.assign(new Error("changed"), { status: 409 }));
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    fireEvent.click(await screen.findByTestId("ctem-accepted-risk-end"));
    const dialog = await screen.findByTestId("ctem-accepted-risk-dialog");
    await within(dialog).findByText("The case reopens as New.");
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Patched" } });
    fireEvent.click(within(dialog).getByTestId("ctem-accepted-risk-confirm"));
    expect((await within(dialog).findByRole("alert")).textContent).toContain("Nothing was saved");
  });

  it("draws no action for a reader, and says who can act", async () => {
    detail = { ...DETAIL, can_change: false };
    open(`${ACCEPTED_RISKS_PATH}/${ID}`);
    expect((await screen.findByTestId("ctem-accepted-risk-read-only")).textContent).toContain("an administrator or a CTEM operator");
    expect(screen.queryByTestId("ctem-accepted-risk-end")).toBeNull();
  });
});

describe("the links kept from the card this page replaced", () => {
  it.each(["/ctem/cases/configuration/validation-risk?card=accepted_risks", "/settings/organization/profile/risk?card=accepted_risks"])("%s opens the page", async (path) => {
    open(path);
    await waitFor(() => expect(screen.getByTestId("at").textContent).toBe(ACCEPTED_RISKS_PATH));
  });
});
