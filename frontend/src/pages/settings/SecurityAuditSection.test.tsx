// SPDX-License-Identifier: Apache-2.0

// Settings > Access and security > Security audit: dismissing and restoring
// several findings at once (#7162).

import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, test, vi } from "vitest";

import { renderWithProviders } from "@/testing/providers";
import type { SecurityAuditFinding, SecurityAuditReport } from "@/types";

import { SecurityAuditSection } from "./SecurityAuditSection";

const { get, put, post } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), api: { get, put, post, delete: vi.fn() } }));
vi.mock("@/hooks/useAuth", async (orig) => ({ ...(await orig<object>()), useAuth: () => ({ isAdmin: true }) }));

const finding = (id: string, severity: string, title: string): SecurityAuditFinding => ({
  id,
  category: id.split(".")[0],
  severity,
  title,
  description: "Text.",
});
// English renders the message ids in tests; the catalogs show "Dismiss all".
const DISMISS_ALL = "Dismiss all (security findings)";

const GUARDRAILS = finding("agents.guardrails_off", "critical", "Guardrails are off");
const DEBUG = finding("infrastructure.debug_mode", "warning", "Debug mode is on");
const IMAGES = finding("web.remote_images", "info", "Remote images are shown");
const KEY = finding("encryption.secret_key_configured", "pass", "Secret key configured");

const dismissed = (item: SecurityAuditFinding): SecurityAuditFinding => ({
  ...item,
  dismissed: { at: "2026-12-28T10:00:00+00:00", severity: item.severity, reason: null, by_user_id: "u-1", by: "Ada Admin" },
});
const report = (findings: SecurityAuditFinding[]): SecurityAuditReport => ({
  timestamp: "2026-12-28T10:00:00+00:00",
  overall_score: "at_risk",
  findings,
  summary: {},
});

function show(findings: SecurityAuditFinding[]) {
  get.mockImplementation((url: string) =>
    Promise.resolve(url === "/security-audit" ? report(findings) : { options: [] }),
  );
  return renderWithProviders(
    <MemoryRouter>
      <SecurityAuditSection />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  get.mockReset();
  put.mockReset();
  post.mockReset();
});

test("Dismiss all asks once, says how many are critical, and sends the reason with every finding", async () => {
  show([GUARDRAILS, DEBUG, IMAGES, KEY]);
  post.mockResolvedValue(report([dismissed(GUARDRAILS), dismissed(DEBUG), dismissed(IMAGES), KEY]));
  fireEvent.click(await screen.findByRole("button", { name: DISMISS_ALL }));

  const dialog = within(await screen.findByRole("dialog", { name: "Dismiss 3 findings?" }));
  expect(dialog.getByText("1 of them is critical.")).toBeTruthy();
  expect(dialog.queryByText(/Only the findings your filters show/)).toBeNull();
  expect(post).not.toHaveBeenCalled();
  fireEvent.change(dialog.getByRole("textbox"), { target: { value: " Pilot platform " } });
  fireEvent.click(dialog.getByRole("button", { name: "Dismiss 3 findings" }));

  await waitFor(() =>
    expect(post).toHaveBeenCalledWith("/security-audit/findings/dismiss", {
      findings: [
        { id: GUARDRAILS.id, severity: "critical" },
        { id: DEBUG.id, severity: "warning" },
        { id: IMAGES.id, severity: "info" },
      ],
      reason: "Pilot platform",
    }),
  );
  expect(await screen.findByText("3 findings dismissed")).toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("button", { name: DISMISS_ALL })).toBeNull();
});

test("Dismiss all covers the findings the filters show, and says so", async () => {
  show([GUARDRAILS, DEBUG, IMAGES, KEY]);
  // The one left out changed in the meantime.
  post.mockResolvedValue(report([GUARDRAILS, dismissed(DEBUG), IMAGES, KEY]));
  await screen.findByRole("button", { name: DISMISS_ALL });
  const filters = within(screen.getByRole("group", { name: "Filter by severity" }));
  fireEvent.click(filters.getByRole("button", { name: /Warning/ }));
  fireEvent.click(filters.getByRole("button", { name: /Info/ }));
  fireEvent.click(screen.getByRole("button", { name: DISMISS_ALL }));

  const dialog = within(await screen.findByRole("dialog", { name: "Dismiss 2 findings?" }));
  expect(dialog.getByText("None of them is critical.")).toBeTruthy();
  expect(dialog.getByText(/Only the findings your filters show are dismissed\./)).toBeTruthy();
  fireEvent.click(dialog.getByRole("button", { name: "Dismiss 2 findings" }));

  expect(await screen.findByText("1 finding dismissed")).toBeTruthy();
  expect(screen.getByText("1 finding changed in the meantime and was not dismissed.")).toBeTruthy();
  expect(post.mock.calls[0][1].findings.map((item: { id: string }) => item.id)).toEqual([DEBUG.id, IMAGES.id]);
});

test("a refused Dismiss all keeps the dialog and the reason", async () => {
  show([GUARDRAILS, DEBUG]);
  post.mockRejectedValue(new Error("Database unavailable"));
  fireEvent.click(await screen.findByRole("button", { name: DISMISS_ALL }));
  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.change(dialog.getByRole("textbox"), { target: { value: "Pilot" } });
  fireEvent.click(dialog.getByRole("button", { name: "Dismiss 2 findings" }));
  expect(await screen.findByText("The findings could not be dismissed")).toBeTruthy();
  expect(dialog.getByRole("textbox")).toHaveValue("Pilot");
});

test("a report with one finding to accept offers no Dismiss all", async () => {
  show([GUARDRAILS, KEY]);
  expect(await screen.findByRole("button", { name: "Dismiss finding" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: DISMISS_ALL })).toBeNull();
});

test("Restore all counts every dismissed finding again", async () => {
  show([dismissed(GUARDRAILS), dismissed(DEBUG), KEY]);
  post.mockResolvedValue(report([GUARDRAILS, DEBUG, KEY]));
  fireEvent.click(await screen.findByRole("button", { name: /Dismissed findings/ }));
  fireEvent.click(screen.getByRole("button", { name: "Restore all" }));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith("/security-audit/findings/restore", { ids: [GUARDRAILS.id, DEBUG.id] }),
  );
  expect(await screen.findByText("2 findings restored")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Restore all" })).toBeNull();
  expect(screen.getByRole("button", { name: DISMISS_ALL })).toBeTruthy();
});
