// SPDX-License-Identifier: Apache-2.0

// The OpenCTI destination (#4944): its Edit filters dialog offers the same finding filters as the other modules plus the
// markings of what it pushes, and its card tells "nothing new" from "nothing found" and says a partial read withdrew nothing.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderWithProviders } from "@/testing/providers";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({ ...(await importOriginal<object>()), api }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: "u-1" }, isAdmin: true }) }));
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

function serve(view: Record<string, unknown>) {
  api.get.mockImplementation(async (path: string) => {
    if (path.startsWith("/exposure-findings/destination-modules/opencti/markings")) {
      return { markings: [{ id: AMBER, label: "TLP:AMBER", type: "TLP" }] };
    }
    if (path === "/exposure-findings/destination-modules") return { modules: [view], not_supported_text: "" };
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

  it("says nothing found when the filters matched nothing, and that a partial read withdrew nothing", async () => {
    serve(opencti({ matched: 0, partial: true }));
    renderWithProviders(<SignalsDestinationsTab />);
    expect(await screen.findByTestId("ctem-destination-nothing")).toHaveTextContent("Nothing found");
    expect(screen.getByTestId("ctem-destination-partial")).toBeInTheDocument();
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
    expect(body.filters).toMatchObject({ finding_kinds: ["vulnerability"], finding_kev: true, markings: [AMBER] });
  });
});
