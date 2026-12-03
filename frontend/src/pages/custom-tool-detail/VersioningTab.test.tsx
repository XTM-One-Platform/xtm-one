// SPDX-License-Identifier: Apache-2.0

// A custom tool's history: rollback is offered to those who may modify the tool,
// on past versions of one edited here, never on one whose content comes from a
// repository; lock and delete are an administrator's.

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CustomTool } from "@/types";
import { VersioningTab } from "./VersioningTab";

const version = (version_number: number, is_active: boolean) => ({
  id: `v${version_number}`,
  version_number,
  author_id: null,
  author_name: "Editor",
  commit_message: `message ${version_number}`,
  is_active,
  is_locked: false,
  created_at: "2026-12-01T10:00:00Z",
});

const idle = { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false };

vi.mock("@/hooks/api/useCustomToolApi", () => ({
  useCustomToolVersions: () => ({ data: [version(2, true), version(1, false)], isLoading: false, isError: false, refetch: vi.fn() }),
  useCustomToolVersionDiff: () => ({ data: undefined }),
  useDeleteCustomToolVersion: () => idle,
  useFetchCustomToolVersion: () => idle,
  useRollbackCustomToolVersion: () => idle,
  useSetCustomToolVersionLock: () => idle,
}));
vi.mock("@/hooks/useCredentialSharingConfirm", () => ({ useCredentialSharingConfirm: () => [null, vi.fn(), false] }));

function page(tool: Partial<CustomTool>, { canManage = true, isAdmin = false } = {}) {
  return (
    <MemoryRouter>
      <VersioningTab tool={{ id: "t1", ...tool } as CustomTool} canManage={canManage} isAdmin={isAdmin} />
    </MemoryRouter>
  );
}

describe("VersioningTab", () => {
  it("offers a rollback to a past version only, and no admin action to others", () => {
    renderWithProviders(page({}));
    expect(screen.getByText("message 1")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Rollback to v1" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Rollback to v2" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Lock version" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete version" })).toBeNull();
  });

  it("shows the history without a rollback to someone who may only use the tool", () => {
    renderWithProviders(page({}, { canManage: false }));
    expect(screen.getByText("message 1")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Rollback to v1" })).toBeNull();
  });

  it("offers no rollback on a tool synced from a repository", () => {
    renderWithProviders(page({ source_id: "s1" }));
    expect(screen.queryByRole("button", { name: "Rollback to v1" })).toBeNull();
  });

  it("lets an administrator lock any version and delete a past one", () => {
    renderWithProviders(page({}, { isAdmin: true }));
    expect(screen.getAllByRole("button", { name: "Lock version" })).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Delete version" })).toHaveLength(1);
  });
});
