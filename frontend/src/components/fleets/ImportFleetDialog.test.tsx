// "Import fleet": a file is checked with a dry run first, the plan is shown,
// an unresolved reference blocks the import until the rest is accepted, and
// the import applies the same text and opens the new fleet.
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { FleetSpecPlan } from "@/hooks/api/useFleetApi";
import { api } from "@/lib/api";
import { renderWithProviders as render } from "@/testing/providers";

import { ImportFleetDialog } from "./ImportFleetDialog";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));
vi.mock("@/hooks/useAiDisabled", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAiDisabled")>()),
  useAiActionDisabled: () => false,
}));

const post = vi.mocked(api.post);
const SPEC = "apiVersion: xtm-one/fleet/v1\nkind: Fleet\nmetadata: {slug: office, name: Office}\n";

function plan(patch: Partial<FleetSpecPlan> = {}): FleetSpecPlan {
  return {
    dry_run: true,
    applied: false,
    fleet_id: null,
    fleet_slug: "office",
    changes: [
      { object: "fleet", name: "office", action: "create", detail: "" },
      { object: "agent", name: "dev", action: "create", detail: "" },
    ],
    unresolved: ["connected agent 'partner' is unknown here"],
    warnings: [],
    ...patch,
  };
}

function open() {
  render(
    <MemoryRouter>
      <ImportFleetDialog open onOpenChange={vi.fn()} />
    </MemoryRouter>,
  );
}

async function pick() {
  const file = new File([SPEC], "office.fleet.yaml", { type: "application/yaml" });
  fireEvent.change(screen.getByLabelText("Fleet file"), { target: { files: [file] } });
  await screen.findByRole("list", { name: "Import plan" });
}

beforeEach(() => vi.clearAllMocks());

describe("ImportFleetDialog", () => {
  it("checks the file with a dry run and shows the plan, nothing written", async () => {
    post.mockResolvedValueOnce(plan());
    open();
    await pick();

    expect(post).toHaveBeenCalledWith("/fleets/apply?dry_run=true", { spec_text: SPEC, allow_partial: false });
    expect(screen.getByText("dev")).toBeTruthy();
    expect(screen.getByText("connected agent 'partner' is unknown here")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Import" }).hasAttribute("disabled")).toBe(true);
  });

  it("imports the rest once the person accepts leaving the unresolved out", async () => {
    const user = userEvent.setup();
    post.mockResolvedValueOnce(plan());
    open();
    await pick();

    await user.click(screen.getByRole("switch", { name: "Import the rest" }));
    post.mockResolvedValueOnce(plan({ dry_run: false, applied: true, fleet_id: "f-new" }));
    await user.click(screen.getByRole("button", { name: "Import" }));

    await waitFor(() =>
      expect(post).toHaveBeenLastCalledWith("/fleets/apply?dry_run=false", { spec_text: SPEC, allow_partial: true }),
    );
  });

  it("says when the file is not a fleet", async () => {
    post.mockRejectedValueOnce(Object.assign(new Error("Not a fleet spec"), { status: 422 }));
    open();
    const file = new File(["{}"], "x.json", { type: "application/json" });
    fireEvent.change(screen.getByLabelText("Fleet file"), { target: { files: [file] } });

    expect(await screen.findByText("This file is not a fleet this platform can read.")).toBeTruthy();
  });
});
