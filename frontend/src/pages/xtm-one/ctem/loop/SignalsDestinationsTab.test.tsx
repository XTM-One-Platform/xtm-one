// SPDX-License-Identifier: Apache-2.0

// The OpenCTI destination (#4944): its Edit filters dialog offers the same finding filters as the other modules plus the
// markings of what it pushes, and its card tells "nothing new" from "nothing found" and says how many findings a cut run left (#5533).

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({ ...(await importOriginal<object>()), api }));
const auth = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: "u-1" }, isAdmin: auth.isAdmin }) }));
vi.mock("@/components/module-run-as/ModuleRunAsField", () => ({ ModuleRunAsField: () => null }));

import { SignalsDestinationsTab } from "./SignalsDestinationsTab";

const RUN_AS = "22222222-2222-4222-8222-222222222222";
const AMBER = "marking-definition--f88d31f6-486f-44da-b317-01333bde0b82";

function opencti(destination: Record<string, unknown>, filters: Record<string, unknown> = {}) {
  return {
    module: "opencti",
    state: "on",
    kinds: ["vulnerability"],
    filterable: true,
    markings_choosable: true,
    sync_id: "s1",
    run_as_user_id: RUN_AS,
    filters,
    destination: {
      sync_id: "s1", state: "ok", pushed: 0, withdrawn: 0, rejected: 0, error: "",
      last_run_at: "2026-12-11T10:00:00Z", last_success_at: "2026-12-11T10:00:00Z", purged_providers: [], ...destination,
    }, // prettier-ignore
  };
}

function serve(
  view: Record<string, unknown>,
  markings: () => Promise<unknown> = async () => ({ markings: [{ id: AMBER, label: "TLP:AMBER", type: "TLP" }] }),
  layerProviders: Record<string, number> = {},
) {
  api.get.mockImplementation(async (path: string) => {
    if (path.startsWith("/exposure-findings/destination-modules/opencti/markings")) return markings();
    if (path === "/exposure-findings/destination-modules") return { modules: [view], not_supported_text: "", layer_providers: layerProviders };
    return [];
  });
}

describe("the OpenCTI destination", () => {
  beforeEach(() => {
    for (const fn of Object.values(api)) fn.mockReset();
    api.post.mockResolvedValue({});
  });

  it("says nothing new when the filters matched findings already pushed", async () => {
    serve(opencti({ matched: 3 }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-nothing")).toHaveTextContent("Nothing new: 3 matching findings are already in OpenCTI.");
  });

  it("says nothing found when the filters matched nothing", async () => {
    serve(opencti({ matched: 0 }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-nothing")).toHaveTextContent("Nothing found");
    expect(screen.queryByTestId("ctem-destination-waiting")).not.toBeInTheDocument();
  });

  it("shows the findings in scope and the skipped ones by reason, and says a run that pushed 0 skipped them all (#5062)", async () => {
    serve(opencti({ matched: 0, in_scope: 12, skipped: { asset_not_pushed: 1, not_a_case: 11, brand_new_reason: 0 } }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-in-scope")).toHaveTextContent("Findings in scope12");
    const rows = within(screen.getByTestId("ctem-destination-skipped")).getAllByRole("listitem");
    expect(rows.map((r) => r.getAttribute("data-reason"))).toEqual(["not_a_case", "asset_not_pushed"]);
    expect(rows[0]).toHaveTextContent("Did not open a case11");
    expect(rows[1]).toHaveTextContent("Asset not pushed by this sync1");
    expect(screen.getByTestId("ctem-destination-nothing")).toHaveTextContent("Nothing pushed: every finding in scope was skipped");
  });

  it("names a skip reason it does not know as another reason", async () => {
    serve(opencti({ matched: 1, pushed: 1, in_scope: 1, skipped: { a_future_reason: 2 } }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-skipped")).toHaveTextContent("Other reason2");
  });

  it("shows no skipped breakdown when nothing was skipped", async () => {
    serve(opencti({ matched: 1, pushed: 1, in_scope: 1, skipped: {} }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-in-scope")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-destination-skipped")).not.toBeInTheDocument();
  });

  it("offers the asset scope as one choice of three, the inventory by default, sent with the save (#5136)", async () => {
    serve(opencti({ matched: 1, pushed: 1 }, { finding_kinds: ["vulnerability"] }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-scope-level")).toHaveTextContent("Findings on the assets of the inventory");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit filters" }));
    const dialog = await screen.findByTestId("ctem-destination-enable-dialog");
    const radios = within(within(dialog).getByTestId("ctem-destination-scope")).getAllByRole("radio");
    expect(radios).toHaveLength(3);
    expect(within(dialog).getByRole("radio", { name: /^Findings on the assets of the inventory$/ })).toBeChecked();
    await user.click(within(dialog).getByRole("radio", { name: /that opened a case/ }));
    await user.click(within(dialog).getByTestId("ctem-destination-enable-submit"));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const calls = api.post.mock.calls as [string, { filters: Record<string, unknown> }][];
    expect(calls[calls.length - 1][1].filters).toMatchObject({ finding_scope: "cases" });
  });

  it("names the filter that removed the most when a run found nothing (#5136)", async () => {
    serve(opencti({ matched: 0, in_scope: 0, zero: { layer_open: 12, removed_by: { kind: 12 }, biggest: "kind" } }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-nothing")).toHaveTextContent("Nothing found: 12 open findings, the filter Kinds of finding removed 12 of them.");
  });

  it("names the sources a Sources filter left out, with their open findings (#5173)", async () => {
    serve(opencti({ matched: 0, in_scope: 0, zero: { layer_open: 14, removed_by: { provider: 11 }, biggest: "provider", removed_providers: { github: 7, defender: 4 } } }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-nothing")).toHaveTextContent("Nothing found: 14 open findings, the filter Sources left out GitHub (7) and");
  });

  it("lists the sources of the open findings layer with their counts in the Sources choices (#5173)", async () => {
    serve(opencti({ matched: 1, pushed: 1 }, { finding_kinds: ["vulnerability"] }), undefined, { github: 7, opencti: 1 });
    renderWithProviders(<SignalsDestinationsTab />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit filters" }));
    const dialog = await screen.findByTestId("ctem-destination-enable-dialog");
    await user.click(within(dialog).getByRole("combobox", { name: "Every source" }));
    // The count is the option's list detail; the chip of a chosen source names it alone (UX r1 B1 of #5176).
    expect(await screen.findByRole("option", { name: /GitHub/ })).toHaveTextContent("GitHub7 open findings");
    expect(screen.getByRole("option", { name: /OpenCTI/ })).toHaveTextContent("OpenCTI1 open finding");
  });

  it("says no source wrote a finding when the layer is empty (#5136)", async () => {
    serve(opencti({ matched: 0, in_scope: 0, zero: { layer_open: 0, removed_by: {}, biggest: "" } }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-nothing")).toHaveTextContent("no source has written an open finding yet");
  });

  it("edits the finding filters and the markings, sent with the save", async () => {
    serve(opencti({ matched: 1, pushed: 1 }, { finding_kinds: ["vulnerability"], finding_kev: true }));
    renderWithProviders(<SignalsDestinationsTab />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit filters" }));
    const dialog = await screen.findByTestId("ctem-destination-enable-dialog");
    expect(within(dialog).getByLabelText("Minimum CVSS score")).toBeInTheDocument();
    await waitFor(() => expect(api.get.mock.calls.some(([p]) => String(p).includes(`run_as_user_id=${RUN_AS}`))).toBe(true));
    await user.click(within(dialog).getByRole("combobox", { name: "Choose markings" }));
    await user.click(await screen.findByRole("option", { name: "TLP:AMBER" }));
    await user.click(within(dialog).getByTestId("ctem-destination-enable-submit"));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const calls = api.post.mock.calls as [string, { filters: Record<string, unknown> }][];
    const [, body] = calls[calls.length - 1];
    expect(body.filters).toMatchObject({ finding_kinds: ["vulnerability"], finding_kev: true, markings: [AMBER], marking_labels: { [AMBER]: "TLP:AMBER" } });
    expect(body.filters).not.toHaveProperty("finding_cases_only");
    expect(body.filters).toMatchObject({ finding_scope: "inventory" });
  });

  it("names a saved marking by its saved label while the markings are read, never its raw id", async () => {
    serve({ ...opencti({ matched: 1 }, { markings: [AMBER] }), saved_markings: [{ id: AMBER, label: "TLP:AMBER" }] }, () => new Promise(() => {}));
    renderWithProviders(<SignalsDestinationsTab />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit filters" }));
    const dialog = await screen.findByTestId("ctem-destination-enable-dialog");
    expect(await within(dialog).findByTestId("ctem-destination-markings-pending")).toHaveTextContent("Reading the markings from OpenCTI...");
    expect(within(dialog).getByText("TLP:AMBER")).toBeInTheDocument();
    expect(within(dialog).queryByText(AMBER)).not.toBeInTheDocument();
  });

  it("says why the markings were not read, with Retry, and names an unlabelled saved marking as not read", async () => {
    const markings = vi.fn().mockRejectedValueOnce(new Error("502 Bad Gateway")).mockResolvedValue({ markings: [{ id: AMBER, label: "TLP:AMBER", type: "TLP" }] });
    serve(opencti({ matched: 1 }, { markings: [AMBER] }), markings);
    renderWithProviders(
      <MemoryRouter>
        <SignalsDestinationsTab />
      </MemoryRouter>,
    );
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit filters" }));
    const dialog = await screen.findByTestId("ctem-destination-enable-dialog");
    const failed = await within(dialog).findByTestId("ctem-destination-markings-failed");
    expect(failed).toHaveTextContent("502 Bad Gateway");
    expect(within(failed).getByRole("link", { name: "Open Integrations" })).toBeInTheDocument();
    expect(within(dialog).getByText("Marking not read")).toBeInTheDocument();
    expect(within(dialog).queryByText(AMBER)).not.toBeInTheDocument();
    await user.click(within(failed).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(within(dialog).queryByTestId("ctem-destination-markings-failed")).not.toBeInTheDocument());
    expect(await within(dialog).findByText("TLP:AMBER")).toBeInTheDocument();
  });
});

describe("Sync now on a destination card (#5058)", () => {
  beforeEach(() => {
    for (const fn of Object.values(api)) fn.mockReset();
  });

  it("queues the run, says it is running with the button disabled, then shows the run's counts without a reload", async () => {
    let current: Record<string, unknown> = { ...opencti({ matched: 0, pushed: 0 }), run_status: null };
    api.get.mockImplementation(async (path: string) => (path === "/exposure-findings/destination-modules" ? { modules: [current], not_supported_text: "" } : []));
    api.post.mockImplementation(async (path: string) => {
      current = { ...current, run_status: "running" };
      return path;
    });
    renderWithProviders(<SignalsDestinationsTab />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Sync OpenCTI now" }));
    expect(api.post).toHaveBeenCalledWith("/exposure-findings/destination-modules/opencti/sync-now", {});
    expect(await screen.findByTestId("ctem-destination-run-status")).toHaveTextContent("Sync running...");
    expect(screen.getByRole("button", { name: "Sync OpenCTI now" })).toBeDisabled();

    current = { ...opencti({ matched: 3, pushed: 2, last_run_at: "2026-12-11T18:00:00Z" }), run_status: null };
    await waitFor(() => expect(screen.queryByTestId("ctem-destination-run-status")).not.toBeInTheDocument(), { timeout: 5000 });
    expect(within(screen.getByTestId("ctem-destination-pushed")).getByText("2")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sync OpenCTI now" })).toBeEnabled();
  });

  it("says a queued run starts within a minute and offers no Sync now on a paused destination", async () => {
    serve({ ...opencti({ matched: 1 }), run_status: "queued" });
    const { unmount } = renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-run-status")).toHaveTextContent("Sync queued: it starts within a minute.");
    expect(screen.getByRole("button", { name: "Sync OpenCTI now" })).toBeDisabled();
    unmount();

    serve({ ...opencti({ matched: 1 }), state: "paused", run_status: null });
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByRole("button", { name: "Edit filters" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sync OpenCTI now" })).not.toBeInTheDocument();
  });

  it("names the run a queued destination waits behind instead of promising a minute (#5592)", async () => {
    serve({ ...opencti({ matched: 1 }), run_status: "queued", waiting_for: "OpenCRQ" });
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-run-status")).toHaveTextContent("Sync queued: waiting for the OpenCRQ run to finish.");
  });

  it("keeps the last finished run's counts and says a restart cut the next one (#5592)", async () => {
    serve(opencti({ matched: 3, pushed: 2, interrupted_at: "2026-12-15T09:00:00Z", retry_at: "2026-12-15T09:05:00Z" }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-interrupted")).toHaveTextContent(/^Interrupted at .+ by a restart, next try at .+\.$/);
    expect(within(screen.getByTestId("ctem-destination-pushed")).getByText("2")).toBeInTheDocument();
  });

  it("says why the sync did not start", async () => {
    serve({ ...opencti({ matched: 1 }), run_status: null });
    api.post.mockRejectedValue(new Error("The findings push to OpenCTI is paused: resume it first"));
    renderWithProviders(<SignalsDestinationsTab />);
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Sync OpenCTI now" });
    const listReads = () => api.get.mock.calls.filter(([p]) => p === "/exposure-findings/destination-modules").length;
    const before = listReads();
    await user.click(button);
    expect(await screen.findByText("The sync did not start")).toBeInTheDocument();
    // The server's reason, never the generic "Request failed" (UX r1 B2 on #5061).
    expect(screen.getByText("The findings push to OpenCTI is paused: resume it first")).toBeInTheDocument();
    // A refusal reads the cards again, so a destination paused elsewhere shows Paused at once (UX r2 B2 on #5061).
    await waitFor(() => expect(listReads()).toBeGreaterThan(before));
  });

  it("shows an empty state and no tiles before the first run (#5267)", async () => {
    serve({ ...opencti({ matched: null, last_run_at: null }), run_status: null });
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-never-run")).toHaveTextContent("No run yet");
    expect(screen.getByTestId("ctem-destination-last-run")).toHaveTextContent("Never run");
    expect(screen.queryByTestId("ctem-destination-counts")).not.toBeInTheDocument();
  });
});

describe("the compact destination card (#5267)", () => {
  beforeEach(() => {
    for (const fn of Object.values(api)) fn.mockReset();
    api.post.mockResolvedValue({});
  });

  const HISTORY = [
    { at: "2026-12-10T10:00:00Z", pushed: 4, rejected: 0, withdrawn: 0, failed: false },
    { at: "2026-12-11T10:00:00Z", pushed: 2, rejected: 1, withdrawn: 1, failed: false },
  ];

  it("shows a healthy run as tiles with the bars of the last runs, rejected neutral at 0, and the scope and sources as chips", async () => {
    serve(opencti({ matched: 2, pushed: 2, in_scope: 5, skipped: { no_cve: 3 }, history: HISTORY }, { finding_providers: ["github"] }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-in-scope")).toHaveTextContent("Findings in scope5");
    expect(screen.getByTestId("ctem-destination-pushed")).toHaveTextContent("2");
    expect(screen.getByTestId("ctem-destination-pushed-bars").children).toHaveLength(2);
    expect(screen.getByTestId("ctem-destination-rejected")).toHaveAttribute("data-tone", "neutral");
    expect(screen.getByTestId("ctem-destination-skipped-total")).toHaveTextContent("3");
    expect(screen.getByTestId("ctem-destination-scope-level")).toHaveTextContent("Findings on the assets of the inventory");
    expect(screen.getByTestId("ctem-destination-sources")).toHaveTextContent("GitHub");
    expect(screen.queryByTestId("ctem-destination-error-button")).not.toBeInTheDocument();
    expect(screen.queryByText("Purge a source")).not.toBeInTheDocument();
  });

  it("explains each tile with an info tip naming the last run, In scope on XTM One's side (Sam, 14 Dec 2026)", async () => {
    serve(opencti({ matched: 2, pushed: 2, in_scope: 5, skipped: { no_cve: 3 }, history: HISTORY }));
    renderWithProviders(<SignalsDestinationsTab />);
    await screen.findByTestId("ctem-destination-in-scope");
    for (const [testId, label] of [
      ["ctem-destination-in-scope", "Findings in scope"],
      ["ctem-destination-pushed", "Findings pushed"],
      ["ctem-destination-rejected", "Findings rejected"],
      ["ctem-destination-skipped-total", "Skipped findings"],
      ["ctem-destination-withdrawn", "Findings withdrawn"],
    ]) {
      expect(within(screen.getByTestId(testId)).getByRole("img", { name: label })).toHaveAttribute("tabindex", "0");
    }
    const user = userEvent.setup();
    await user.hover(within(screen.getByTestId("ctem-destination-in-scope")).getByRole("img", { name: "Findings in scope" }));
    expect((await screen.findAllByText(/Not a count of what OpenCTI holds\./)).length).toBeGreaterThan(0);
    await user.hover(within(screen.getByTestId("ctem-destination-pushed")).getByRole("img", { name: "Findings pushed" }));
    expect((await screen.findAllByText(/only those OpenCTI does not hold yet\. The bars show the last runs, this one included\./)).length).toBeGreaterThan(0);
  });

  it("names the bars in a tip only when the tile draws them, from two runs (UX r1 B2 on #5516)", async () => {
    serve(opencti({ matched: 2, pushed: 2, in_scope: 5, history: [HISTORY[1]] }));
    renderWithProviders(<SignalsDestinationsTab />);
    const tile = await screen.findByTestId("ctem-destination-pushed");
    expect(screen.queryByTestId("ctem-destination-pushed-bars")).not.toBeInTheDocument();
    await userEvent.setup().hover(within(tile).getByRole("img", { name: "Findings pushed" }));
    expect((await screen.findAllByText(/only those OpenCTI does not hold yet\./)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/The bars show/)).not.toBeInTheDocument();
  });

  it("says in one sentence how many findings a cut run left, with no chip (#5533)", async () => {
    serve(opencti({ matched: 1, pushed: 1, in_scope: 20000, partial: true, waiting: 12400 }));
    renderWithProviders(<SignalsDestinationsTab />);
    const waiting = await screen.findByTestId("ctem-destination-waiting");
    // UX r1 B1 on #5536: the count is compact, its exact value on hover.
    expect(waiting).toHaveTextContent("12.4K findings wait for the next run; nothing is withdrawn until all are read.");
    expect(waiting).toHaveAttribute("title", "12,400");
    expect(screen.queryByText("Partial read")).not.toBeInTheDocument();
    expect(screen.queryByTestId("ctem-destination-partial")).not.toBeInTheDocument();
  });

  it("says nothing for a cut run stored without a count, never '0 findings wait' (UX r1 B2 on #5536)", async () => {
    serve(opencti({ matched: 1, pushed: 1, in_scope: 20000, partial: true }));
    const { unmount } = renderWithProviders(<SignalsDestinationsTab />);
    await screen.findByTestId("ctem-destination-in-scope");
    expect(screen.queryByTestId("ctem-destination-waiting")).not.toBeInTheDocument();
    unmount();
    serve(opencti({ matched: 1, pushed: 1, in_scope: 20000, partial: true, waiting: 0 }));
    renderWithProviders(<SignalsDestinationsTab />);
    await screen.findByTestId("ctem-destination-in-scope");
    expect(screen.queryByTestId("ctem-destination-waiting")).not.toBeInTheDocument();
  });

  it("draws the 'Nothing new' count compact with its exact value on hover (UX r1 A1 on #5536)", async () => {
    serve(opencti({ matched: 58000, pushed: 0, in_scope: 58000 }));
    renderWithProviders(<SignalsDestinationsTab />);
    const nothing = await screen.findByTestId("ctem-destination-nothing");
    expect(nothing).toHaveTextContent("Nothing new: 58K matching findings are already in OpenCTI.");
    expect(nothing).toHaveAttribute("title", "58,000");
  });

  it("says nothing about waiting findings after a whole read (#5533)", async () => {
    serve(opencti({ matched: 1, pushed: 1, in_scope: 60000, waiting: 0 }));
    renderWithProviders(<SignalsDestinationsTab />);
    await screen.findByTestId("ctem-destination-in-scope");
    expect(screen.queryByTestId("ctem-destination-waiting")).not.toBeInTheDocument();
  });

  it("draws a large count compact with its exact value on hover (UX r1 B4 on #5279)", async () => {
    serve(opencti({ matched: 12900, pushed: 12900, in_scope: 15000, skipped: { no_cve: 1500 } }));
    renderWithProviders(<SignalsDestinationsTab />);
    const pushed = await screen.findByTestId("ctem-destination-pushed-value");
    expect(pushed).toHaveTextContent("12.9K");
    expect(within(pushed).getByTitle("12,900")).toBeInTheDocument();
    expect(within(screen.getByTestId("ctem-destination-skipped")).getByTitle("1,500")).toHaveTextContent("1.5K");
  });

  it("keeps the static chips out of the tab order and draws them with the design system Chip (UX r1 B3 on #5279)", async () => {
    serve(opencti({ matched: 1, pushed: 1 }, { finding_providers: ["github"] }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-scope-level")).not.toHaveAttribute("tabindex");
    for (const file of ["SignalsDestinationsTab.tsx", "DestinationCardParts.tsx"]) {
      expect(readFileSync(join(__dirname, file), "utf8")).not.toMatch(/export function Chip\b|function Chip\(/);
    }
  });

  it("puts a failed run behind one button whose dialog lists each bundle and names the fix of an auth error", async () => {
    serve(
      opencti({
        pushed: 0,
        rejected: 4,
        error: "OpenCTI: 2 of 3 bundles failed",
        error_kind: "auth",
        bundles_failed: 2,
        bundles_total: 3,
        bundle_errors: [
          { bundle: "1", error: "401 Unauthorized", at: "2026-12-11T10:00:00Z" },
          { bundle: "2", error: "401 Unauthorized", at: "2026-12-11T10:00:05Z" },
        ],
      }),
    );
    renderWithProviders(
      <MemoryRouter>
        <SignalsDestinationsTab />
      </MemoryRouter>,
    );
    const button = await screen.findByTestId("ctem-destination-error-button");
    expect(button).toHaveTextContent("Last run failed: 2 bundles of 3");
    expect(screen.getByTestId("ctem-destination-rejected")).toHaveAttribute("data-tone", "error");
    expect(screen.queryByText("OpenCTI: 2 of 3 bundles failed")).not.toBeInTheDocument();
    await userEvent.setup().click(button);
    const dialog = await screen.findByTestId("ctem-destination-error-dialog");
    expect(within(dialog).getByTestId("ctem-destination-error-cause")).toHaveTextContent("The module refused the token.");
    expect(within(dialog).getByRole("link", { name: "Open Integrations" })).toBeInTheDocument();
    expect(within(within(dialog).getByTestId("ctem-destination-bundle-errors")).getAllByRole("listitem")).toHaveLength(2);
  });

  it("names no Base URL fix for a timeout", async () => {
    serve(opencti({ error: "timed out", error_kind: "timeout" }));
    renderWithProviders(
      <MemoryRouter>
        <SignalsDestinationsTab />
      </MemoryRouter>,
    );
    const button = await screen.findByTestId("ctem-destination-error-button");
    expect(button).toHaveTextContent("Last run failed");
    await userEvent.setup().click(button);
    const dialog = await screen.findByTestId("ctem-destination-error-dialog");
    expect(dialog).toHaveTextContent("The module did not answer in time.");
    expect(dialog).toHaveTextContent("timed out");
    expect(within(dialog).queryByTestId("ctem-destination-error-fix")).not.toBeInTheDocument();
  });

  it("keeps the Base URL fix for an unclassified error, as OpenCRQ and OpenAEV report it (review on #5279)", async () => {
    serve(opencti({ error: "404 Not Found" }));
    renderWithProviders(
      <MemoryRouter>
        <SignalsDestinationsTab />
      </MemoryRouter>,
    );
    await userEvent.setup().click(await screen.findByTestId("ctem-destination-error-button"));
    const dialog = await screen.findByTestId("ctem-destination-error-dialog");
    expect(dialog).toHaveTextContent("404 Not Found");
    expect(within(dialog).getByTestId("ctem-destination-error-fix")).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: "Open Integrations" })).toBeInTheDocument();
  });

  it("purges a source from the menu through a dialog", async () => {
    serve(opencti({ matched: 1, pushed: 1 }));
    api.get.mockImplementation(async (path: string) => {
      if (path === "/exposure-findings/destination-modules") return { modules: [opencti({ matched: 1, pushed: 1 })], not_supported_text: "" };
      return [{ provider: "github" }];
    });
    renderWithProviders(<SignalsDestinationsTab />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Actions for OpenCTI" }));
    await user.click(await screen.findByRole("menuitem", { name: "Purge a source..." }));
    const dialog = await screen.findByTestId("ctem-destination-purge-dialog");
    expect(dialog).toHaveTextContent("Its findings are withdrawn at the next run.");
    expect(within(dialog).getByTestId("ctem-destination-purge-submit")).toBeDisabled();
  });

  it("shows an off destination with its purpose and Enable, without tiles", async () => {
    serve({ ...opencti({}), state: "off", destination: null });
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-enable")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-destination-counts")).not.toBeInTheDocument();
    expect(screen.getByText("Vulnerabilities and observables on the assets of your inventory.")).toBeInTheDocument();
  });
});

describe("a CTEM viewer on a destination (#5130 UX r1 B1)", () => {
  beforeEach(() => {
    for (const fn of Object.values(api)) fn.mockReset();
    auth.isAdmin = false;
    return () => {
      auth.isAdmin = true;
    };
  });

  it("reads a failed run without the administrator's fix: no Base URL instruction, no Open Integrations", async () => {
    serve({ ...opencti({ matched: 1, error: "401 Unauthorized", error_kind: "auth" }), run_status: null });
    renderWithProviders(
      <MemoryRouter>
        <SignalsDestinationsTab />
      </MemoryRouter>,
    );
    await userEvent.setup().click(await screen.findByTestId("ctem-destination-error-button"));
    const failed = await screen.findByTestId("ctem-destination-error-dialog");
    expect(failed).toHaveTextContent("The last run to OpenCTI failed.");
    expect(failed).toHaveTextContent("401 Unauthorized");
    expect(failed).not.toHaveTextContent("Base URL");
    expect(within(failed).queryByRole("link", { name: "Open Integrations" })).not.toBeInTheDocument();
  });
});
