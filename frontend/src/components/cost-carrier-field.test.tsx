// SPDX-License-Identifier: Apache-2.0

// Who an agent or a fleet is charged to (#6669): who pays and why, a person charged from now or
// from a past day, the choice cleared, and a refusal or a failed read said in place.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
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
  it.each([
    [{}, "Olive Owner", /The owner, as nobody else is chosen/],
    [{ payer: { via: "fleet" as const, ...ADA } }, "Ada Lovelace", /Chosen on its fleet/],
    [{ payer: null }, "Whoever uses it", /A built-in agent has no owner/],
    [{ carrier: { ...ADA, since: "2026-12-01T09:00:00Z", active: true } }, "Ada Lovelace", /Since .*Their quota and their department/],
    [{ carrier: { ...ADA, since: "2026-12-01T09:00:00Z", active: false } }, "Ada Lovelace", /deactivated: the owner pays/],
  ])("names who pays and why (%#)", async (state, name, why) => {
    view = { ...view, ...state };
    renderWithProviders(<CostCarrierField scope="agent" entityId="a-1" entityName="Triage" />);
    await waitFor(async () => expect(await field()).toHaveValue(name));
    expect(screen.getByText(why)).toBeTruthy();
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

  it("shows why the server refused and keeps the dialog open", async () => {
    put.mockRejectedValue(new Error("ada@example.test is deactivated and cannot carry a quota."));
    renderWithProviders(<CostCarrierField scope="agent" entityId="a-1" entityName="Triage" />);
    const dialog = await pickAda();
    fireEvent.click(dialog.getByRole("button", { name: "Charge this person" }));
    expect(await dialog.findByText(/cannot carry a quota/)).toBeTruthy();
  });

  it("clears the choice after a confirmation", async () => {
    view = { carrier: { ...ADA, since: "2026-12-01T09:00:00Z", active: true } };
    renderWithProviders(<CostCarrierField scope="fleet" entityId="f-1" entityName="Finance Office" />);
    fireEvent.click(await screen.findByRole("button", { name: "Clear" }));
    expect(put).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Stop charging" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/insights/carriers", { kind: "fleet", id: "f-1", person: null, since: null }));
  });

  it("says a failed read in the field and offers no change", async () => {
    get.mockRejectedValue(new Error("down"));
    renderWithProviders(<CostCarrierField scope="fleet" entityId="f-1" entityName="Finance Office" />);
    expect(await screen.findByText("Who pays could not be read. Try again later.")).toBeTruthy();
    expect(await field()).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Change" })).toBeDisabled();
  });
});
