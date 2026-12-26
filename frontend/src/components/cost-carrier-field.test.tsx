// SPDX-License-Identifier: Apache-2.0

// Who an agent or a fleet is charged to (#6669): who pays and why, a person charged from now or
// from a past day, the choice cleared, and a refusal or a failed read said in place.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { IntlProvider } from "react-intl";

import { api } from "@/lib/api";
import { renderWithProviders, testQueryClient } from "@/testing/providers";
import type { CostCarrierView } from "@/types";
import { CostCarrierField } from "./cost-carrier-field";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const put = vi.mocked(api.put);
const ADA = { user_id: "u-ada", email: "ada@example.test", full_name: "Ada Lovelace" };

let view: Partial<CostCarrierView>;

beforeEach(() => {
  vi.clearAllMocks();
  view = { carrier: null, payer: { via: "owner", user_id: "u-o", email: "owner@example.test", full_name: "Olive Owner" } };
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/insights/carriers?")) return { carriers: [{ kind: "agent", id: "a-1", name: "Triage", ...view }] };
    if (path.startsWith("/users/directory")) return [{ id: "u-ada", email: ADA.email, full_name: ADA.full_name }];
    throw new Error(`unexpected GET ${path}`);
  });
  put.mockResolvedValue({});
});

const field = () => screen.findByRole("textbox", { name: "Quota and cost charged to" });

async function pickAda() {
  const change = await screen.findByRole("button", { name: "Change" });
  // Offered once who pays is known.
  await waitFor(() => expect(change).toBeEnabled());
  fireEvent.click(change);
  const dialog = within(await screen.findByRole("dialog"));
  const person = dialog.getByRole("combobox", { name: "Person" });
  fireEvent.click(person);
  fireEvent.change(person, { target: { value: "ada" } });
  fireEvent.click(await screen.findByText("Ada Lovelace"));
  return dialog;
}

describe("CostCarrierField", () => {
  const SINCE = "2026-12-01T09:00:00Z";

  it.each([
    ["agent" as const, {}, "Olive Owner", /The owner, as no active person is chosen/],
    ["agent" as const, { payer: { via: "fleet" as const, ...ADA } }, "Ada Lovelace", /Chosen on its fleet/],
    ["agent" as const, { payer: null }, "Whoever uses it", /A built-in agent has no owner/],
    ["agent" as const, { carrier: { ...ADA, since: SINCE, active: true } }, "Ada Lovelace", /Since .*Their quota and their department/],
    ["agent" as const, { carrier: { ...ADA, since: SINCE, active: false } }, "Ada Lovelace", /deactivated: the owner pays/],
    ["agent" as const, { carrier: { ...ADA, since: SINCE, active: false }, payer: null }, "Ada Lovelace", /deactivated: whoever uses the agent pays/],
    ["fleet" as const, {}, "Nobody chosen", "Each home agent counts for its owner, a built-in one for whoever uses it."],
    ["fleet" as const, { carrier: { ...ADA, since: SINCE, active: false } }, "Ada Lovelace", /deactivated: until you choose someone else, each home agent/],
  ])("names who pays and why (%s, %#)", async (scope, state, name, why) => {
    view = { ...view, ...state };
    renderWithProviders(<CostCarrierField scope={scope} entityId="a-1" entityName="Triage" />);
    await waitFor(async () => expect(await field()).toHaveValue(name));
    expect(screen.getByText(why)).toBeTruthy();
  });

  // A past day is stored as its midnight UTC; "from now" is an instant of the person's own day.
  it.each([
    ["2026-12-01T00:00:00+00:00", /Since Dec 1, 2026\./],
    ["2026-12-01T02:30:00+00:00", /Since Nov 30, 2026\./],
  ])("shows the day picked in a zone west of UTC (%s)", async (since, shown) => {
    view = { ...view, carrier: { ...ADA, since, active: true } };
    renderWithProviders(
      <IntlProvider locale="en" timeZone="America/New_York" onError={() => {}}>
        <CostCarrierField scope="agent" entityId="a-1" entityName="Triage" />
      </IntlProvider>,
    );
    expect(await screen.findByText(shown)).toBeTruthy();
  });

  it("charges a person from now, without submitting the form around it", async () => {
    const outer = vi.fn((event: React.FormEvent) => event.preventDefault());
    renderWithProviders(
      <form onSubmit={outer}>
        <CostCarrierField scope="agent" entityId="a-1" entityName="Triage" />
      </form>,
    );
    const dialog = await pickAda();
    fireEvent.click(dialog.getByRole("button", { name: "Charge this person" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/insights/carriers", { kind: "agent", id: "a-1", person: "u-ada", since: null }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(outer).not.toHaveBeenCalled();
  });

  it("shows why the server refused, once, and keeps the dialog open", async () => {
    put.mockRejectedValue(new Error("ada@example.test is deactivated and cannot carry a quota."));
    renderWithProviders(<CostCarrierField scope="agent" entityId="a-1" entityName="Triage" />, {
      client: testQueryClient({ appMutationCache: true }),
    });
    const dialog = await pickAda();
    fireEvent.click(dialog.getByRole("button", { name: "Charge this person" }));
    expect(await dialog.findByText(/cannot carry a quota/)).toBeTruthy();
    expect(screen.getAllByText(/cannot carry a quota/)).toHaveLength(1);
  });

  async function clearChoice(scope: "agent" | "fleet", name: string) {
    view = { ...view, carrier: { ...ADA, since: "2026-12-01T09:00:00Z", active: true } };
    renderWithProviders(<CostCarrierField scope={scope} entityId="e-1" entityName={name} />, {
      client: testQueryClient({ appMutationCache: true }),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Clear" }));
    expect(put).not.toHaveBeenCalled();
    expect(await screen.findByText(/or to whoever uses it for a built-in agent/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Stop charging" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/insights/carriers", { kind: scope, id: "e-1", person: null, since: null }));
  }

  it.each([
    ["agent" as const, "Triage"],
    ["fleet" as const, "Finance Office"],
  ])("clears the choice made on the %s after a confirmation, says who was cleared and keeps the focus on the field", async (scope, name) => {
    put.mockImplementation(async () => {
      // The fleet's person pays next, not the owner.
      view = { carrier: null, payer: { via: "fleet", user_id: "u-f", email: "fay@example.test", full_name: "Fay Finance" } };
      return {};
    });
    await clearChoice(scope, name);
    expect(await screen.findByText(`${name} is no longer charged to Ada Lovelace`)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Change" })).toHaveFocus());
  });

  it("says once that a refused clear changed nothing", async () => {
    put.mockRejectedValue(new Error("Only an administrator can do this."));
    await clearChoice("agent", "Triage");
    expect((await screen.findAllByText(/Only an administrator/)).length).toBeGreaterThan(0);
    expect(screen.getAllByText("Nothing was changed").length).toBeGreaterThan(0);
    // The app's own error toast would say it a second time.
    expect(screen.queryByText("Error")).toBeNull();
  });

  it("says a failed read in the field and offers no change", async () => {
    get.mockRejectedValue(new Error("down"));
    renderWithProviders(<CostCarrierField scope="fleet" entityId="f-1" entityName="Finance Office" />);
    expect(await screen.findByText("Who pays could not be read. Try again later.")).toBeTruthy();
    expect(await field()).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Change" })).toBeDisabled();
  });
});
