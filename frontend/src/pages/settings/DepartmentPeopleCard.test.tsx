// SPDX-License-Identifier: Apache-2.0

// The people of the Departments screen (#6669): the department and what decided it per person, and
// the main department set on one person or on the selection, refused all or nothing.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders, testQueryClient } from "@/testing/providers";
import type { DepartmentPeoplePage } from "@/types";
import { DepartmentPeopleCard } from "./DepartmentPeopleCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const put = vi.mocked(api.put);

const PAGE: DepartmentPeoplePage = {
  people: [
    { user_id: "u-1", email: "ada@example.test", full_name: "Ada", directory_department: "R&D", source: "main", department_id: "d-fin", department: "Finance" },
    { user_id: "u-2", email: "bob@example.test", full_name: null, directory_department: null, source: null, department_id: null, department: null },
  ],
  total: 2,
  total_all: 7,
};

const DEPARTMENTS = [
  { id: "d-eng", name: "Engineering" },
  { id: "d-fin", name: "Finance" },
];

beforeEach(() => {
  vi.clearAllMocks();
  get.mockResolvedValue(PAGE);
  put.mockResolvedValue({ people: [] });
});

const draw = (at = "/", client = testQueryClient()) =>
  renderWithProviders(
    <MemoryRouter initialEntries={[at]}>
      <DepartmentPeopleCard departments={DEPARTMENTS} />
    </MemoryRouter>,
    { client },
  );

async function choose(name: string) {
  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.click(dialog.getByRole("combobox", { name: "Main department" }));
  fireEvent.click(await screen.findByRole("option", { name }));
  fireEvent.click(dialog.getByRole("button", { name: "Save" }));
  return dialog;
}

describe("DepartmentPeopleCard", () => {
  it("names each person's department and what decided it", async () => {
    draw();
    const [ada, bob] = await screen.findAllByTestId("settings.departments.person-row");
    expect(ada).toHaveTextContent("Finance");
    expect(ada).toHaveTextContent("Main department");
    expect(bob).toHaveTextContent("Unassigned");
    expect(bob).toHaveTextContent("Nothing matches");
  });

  it("asks the server for the filters and the sort of the link", async () => {
    draw("/?odpp_f_department=unassigned&odpp_q=bob");
    await screen.findAllByTestId("settings.departments.person-row");
    const asked = new URLSearchParams(String(get.mock.lastCall![0]).split("?")[1]);
    expect([asked.get("search"), asked.getAll("department"), asked.get("sort"), asked.get("limit")]).toEqual(["bob", ["unassigned"], "person", "25"]);
  });

  it("sets the main department of one person", async () => {
    draw();
    fireEvent.click(await screen.findByRole("button", { name: "Set the main department of bob@example.test" }));
    await choose("Engineering");
    await waitFor(() => expect(put).toHaveBeenCalledWith("/insights/departments/people", { people: ["u-2"], department: "d-eng" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("clears it on the whole selection", async () => {
    draw();
    const [first] = await screen.findAllByTestId("settings.departments.person-row");
    const all = first.closest("table")!.querySelector<HTMLElement>("thead [role=checkbox], thead input[type=checkbox]")!;
    fireEvent.click(all);
    fireEvent.click(await screen.findByRole("button", { name: "Set main department" }));
    expect(within(await screen.findByRole("dialog")).getByText("2 people selected")).toBeTruthy();
    await choose("No main department");
    await waitFor(() => expect(put).toHaveBeenCalledWith("/insights/departments/people", { people: ["u-1", "u-2"], department: null }));
  });

  it("opens on the main department one person already has, and on none otherwise", async () => {
    draw();
    fireEvent.click(await screen.findByRole("button", { name: "Set the main department of Ada" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByRole("combobox", { name: "Main department" })).toHaveValue("Finance");
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    fireEvent.click(await screen.findByRole("button", { name: "Set the main department of bob@example.test" }));
    expect(within(await screen.findByRole("dialog")).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("keeps the dialog open on a refusal and says why, once", async () => {
    put.mockRejectedValue(new Error("No person ghost; nothing was changed."));
    draw("/", testQueryClient({ appMutationCache: true }));
    fireEvent.click(await screen.findByRole("button", { name: "Set the main department of bob@example.test" }));
    const dialog = await choose("Engineering");
    expect(await dialog.findByText(/No person ghost/)).toBeTruthy();
    expect(screen.getAllByText(/No person ghost/)).toHaveLength(1);
  });
});
