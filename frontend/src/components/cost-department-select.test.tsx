// The cost department picker of an agent or a fleet (#6349): the saved departments, a clear,
// a deleted department kept readable, and a failed read said in the field, never the page.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { CostDepartmentSelect } from "./cost-department-select";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);

const MAPPING = {
  departments: [
    { id: "d-legal", name: "Legal", description: null, directory_values: [] },
    { id: "d-fin", name: "Finance", description: null, directory_values: [] },
  ],
  rules: [],
  settings: { sources: ["directory", "groups"], directory_attribute: "department" },
  backfill: { started: true, completed_at: null, cursor_date: null, rewrite_requested_at: null },
};

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/insights/departments") return MAPPING;
    if (path.startsWith("/insights/carriers?")) return { carriers: [] };
    throw new Error(`unexpected GET ${path}`);
  });
});

describe("CostDepartmentSelect", () => {
  it("shows the saved department by name and explains the fallback", async () => {
    renderWithProviders(<CostDepartmentSelect scope="agent" entityId="e-1" value="d-legal" onChange={() => {}} />);
    expect(await screen.findByDisplayValue("Legal")).toBeTruthy();
    expect(screen.getByText(/Empty: the fleet's, then the owner's department/)).toBeTruthy();
  });

  it("offers the departments and reports the one picked", async () => {
    const onChange = vi.fn();
    renderWithProviders(<CostDepartmentSelect scope="fleet" entityId="e-1" value={null} onChange={onChange} />);
    await waitFor(() => expect(get).toHaveBeenCalledWith("/insights/departments"));
    fireEvent.click(screen.getByRole("combobox", { name: "Cost department" }));
    fireEvent.click(await screen.findByText("Finance"));
    expect(onChange).toHaveBeenCalledWith("d-fin");
  });

  it("keeps a department deleted since it was set readable", async () => {
    renderWithProviders(<CostDepartmentSelect scope="agent" entityId="e-1" value="d-gone" onChange={() => {}} />);
    expect(await screen.findByDisplayValue("A deleted department")).toBeTruthy();
  });

  it("says why a stored department is not applied, and keeps it", async () => {
    const { rerender } = renderWithProviders(
      <CostDepartmentSelect scope="agent" entityId="e-1" value="d-legal" onChange={() => {}} notApplied="owner_accountable" />,
    );
    expect(await screen.findByDisplayValue("Legal")).toBeTruthy();
    expect(screen.getByText(/Not applied: this agent has an owner/)).toBeTruthy();
    expect(screen.queryByText(/Empty: the fleet's/)).toBeNull();
    rerender(<CostDepartmentSelect scope="fleet" entityId="e-1" value="d-legal" onChange={() => {}} notApplied="no_builtin_member" />);
    expect(await screen.findByText(/Not applied: no home member is a built-in agent/)).toBeTruthy();
  });

  it("says that the person charged for the agent or its fleet wins", async () => {
    get.mockImplementation(async (path: string) =>
      path === "/insights/departments"
        ? MAPPING
        : { carriers: [{ kind: "agent", id: "e-1", name: "Triage", carrier: null, payer: { via: "fleet", user_id: "u-1", email: "ada@example.test", full_name: "Ada", quota: false } }] },
    );
    renderWithProviders(<CostDepartmentSelect scope="agent" entityId="e-1" value="d-legal" onChange={() => {}} />);
    expect(await screen.findByText(/Not applied: the person charged for the cost/)).toBeTruthy();
    expect(await screen.findByDisplayValue("Legal")).toBeTruthy();
  });

  it("says a failed read in the field and marks it invalid", async () => {
    get.mockRejectedValue(new Error("down"));
    renderWithProviders(<CostDepartmentSelect scope="fleet" entityId="e-1" value={null} onChange={() => {}} />);
    expect(await screen.findByText("The departments could not be read. Try again later.")).toBeTruthy();
    expect(screen.getByRole("combobox", { name: "Cost department" }).getAttribute("aria-invalid")).toBe("true");
  });
});
