// SPDX-License-Identifier: Apache-2.0

import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, test, vi } from "vitest";

import { renderWithProviders } from "@/testing/providers";
import type { SecurityAuditFinding } from "@/types";

import { filterFindings, NO_FILTERS } from "./security-audit";
import { SecurityAuditObjects } from "./SecurityAuditObjects";

const flags = vi.hoisted(() => ({ flowBuilder: true }));
vi.mock("@/hooks/useFeatureFlag", () => ({ useFeatureFlag: () => flags.flowBuilder }));

beforeEach(() => {
  flags.flowBuilder = true;
});

function finding(fields: Partial<SecurityAuditFinding>): SecurityAuditFinding {
  return { category: "integrations", severity: "warning", title: "Open webhooks", description: "Text.", ...fields };
}

function show(fields: Partial<SecurityAuditFinding>) {
  return renderWithProviders(
    <MemoryRouter>
      <SecurityAuditObjects finding={finding(fields)} />
    </MemoryRouter>,
  );
}

test("each object links by its name to where it is fixed", () => {
  show({
    objects: [
      { kind: "integration", id: "i-1", name: "Code", type: "GitHub", field: "Webhook secret" },
      { kind: "assignment", id: "a-1", name: "Triage" },
      { kind: "flow", id: "f-1", name: "Intake" },
      { kind: "channel_bot", id: "b-1", name: "Support", type: "Telegram", field: "Webhook secret token" },
    ],
    objects_total: 4,
  });
  expect(screen.getAllByRole("link").map((link) => [link.textContent, link.getAttribute("href")])).toEqual([
    ["Code", "/integrations/i-1"],
    ["Triage", "/agents/assignments/a-1"],
    ["Intake", "/flows/library/f-1"],
    ["Support", "/settings/integrations/channels?bot=b-1"],
  ]);
  const items = screen.getAllByRole("listitem");
  expect(items).toHaveLength(4);
  expect(items[0].textContent).toBe("Code (GitHub)Field to fill in: Webhook secret");
  expect(screen.queryByText(/i-1/)).toBeNull();
});

test("a path to block is shown whole, as code", () => {
  show({
    objects: [{ kind: "integration", id: "i-1", name: "Pages", path_to_block: "/api/hooks/integrations/i-1/assignments/" }],
    objects_total: 1,
  });
  expect(screen.getByText("/api/hooks/integrations/i-1/assignments/").tagName).toBe("CODE");
});

test("what is not listed is counted, and a deleted object has no link", () => {
  show({ objects: [{ kind: "assignment" }, { kind: "integration" }], objects_total: 6 });
  const list = within(screen.getByTestId("security-audit-objects"));
  expect(list.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "Deleted assignment",
    "Deleted integration",
    "4 more",
  ]);
  expect(list.queryByRole("link")).toBeNull();
});

test("a flow has no link while the flow builder is off", () => {
  flags.flowBuilder = false;
  show({ objects: [{ kind: "flow", id: "f-1", name: "Intake" }], objects_total: 1 });
  expect(screen.getByText("Intake")).toBeTruthy();
  expect(screen.queryByRole("link")).toBeNull();
});

test("a finding that names no object draws no list", () => {
  expect(show({}).container.innerHTML).toBe("");
});

test("the search finds a finding by the name of an object", () => {
  const named = finding({ objects: [{ kind: "flow", id: "f-1", name: "Intake" }], objects_total: 1 });
  expect(filterFindings([named, finding({})], { ...NO_FILTERS, query: "intake" })).toEqual([named]);
});
