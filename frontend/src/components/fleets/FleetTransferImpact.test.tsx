// What a fleet transfer stops, sentence by sentence (#6651, UX round 1 B1-B4):
// the hint names only what is listed, figures are compact with the exact one on
// hover, names are joined in the reader's language, and Check again keeps the
// keyboard focus while it reads.
import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { FleetTransferImpact as Impact, FleetTransferResult } from "@/hooks/api/useFleetApi";
import es from "@/i18n/lang/es.json";
import { renderWithProviders } from "@/testing/providers";

import { FleetTransferImpact } from "./FleetTransferImpact";

const MAILBOX = { id: "i1", name: "Mailbox", provider: "microsoft", agents: ["Lead", "Writer"] };

function answer(impact: Partial<Impact>): FleetTransferResult {
  return {
    fleet: { id: "f1", name: "Office" },
    transferred: false,
    agents_transferred: ["Lead"],
    agents_kept: [],
    warnings: [],
    impact: {
      workspace: null,
      integrations: [],
      handovers: [],
      automations: [],
      open_work_items: 0,
      shared_states: 0,
      recent_runs: 0,
      quota: null,
      ...impact,
    },
  } as unknown as FleetTransferResult;
}

function show(impact: Partial<Impact>, locale = "en") {
  return renderWithProviders(<FleetTransferImpact check={answer(impact)} error={null} checking={false} onCheckAgain={vi.fn()} />, { locale });
}

describe("FleetTransferImpact", () => {
  it.each([
    [
      "the integrations and the workspace",
      { workspace: "Office room", integrations: [MAILBOX] },
      "Nothing is shared for you: share the integrations and the workspace listed here with the new owner first.",
    ],
    ["the workspace alone", { workspace: "Office room" }, "Nothing is shared for you: share the workspace with the new owner first."],
    [
      "the integrations alone",
      { integrations: [MAILBOX] },
      "Nothing is shared for you: share the integrations listed here with the new owner first.",
    ],
  ])("says to share %s when that is what is lost", (_, impact, sentence) => {
    show(impact);
    expect(screen.getAllByText(/^Nothing is shared for you/).map((line) => line.textContent)).toEqual([sentence]);
  });

  it("says nothing about sharing when nothing listed can be shared", () => {
    show({ open_work_items: 2 });
    expect(screen.queryByText(/^Nothing is shared for you/)).toBeNull();
  });

  it("writes every count compact, the exact one on hover", () => {
    show({
      open_work_items: 12345,
      shared_states: 2345,
      handovers: Array.from({ length: 1234 }, () => ({ from_agent: "Lead", to_agent: "Writer" })),
    });
    expect(screen.getByText(/^12\.3K open work items stay/).getAttribute("title")).toMatch(/^12,345 open work items stay/);
    expect(screen.getByText(/^2\.3K shared state entries stay/).getAttribute("title")).toMatch(/^2,345 shared state entries stay/);
    expect(screen.getByText("1.2K handovers are switched off").getAttribute("title")).toBe("1,234 handovers are switched off");
  });

  it("keeps the singular and no hover text for one", () => {
    show({ open_work_items: 1 });
    expect(screen.getByText(/^1 open work item stays with the former owner/).getAttribute("title")).toBeNull();
  });

  it.each([
    ["en", "Used by Lead and Writer"],
    ["fr", "Utilisée par Lead et Writer"],
    ["es", "Usada por Lead y Writer"],
    ["ja", "使用元: Lead、Writer"],
  ])("joins the agents of an integration in %s", (locale, line) => {
    show({ integrations: [MAILBOX] }, locale);
    expect(screen.getByText(line)).toBeTruthy();
  });

  it.each([
    ["fr", "un agent que vous ne pouvez pas ouvrir vers Writer"],
    ["es", "De un agente que no puede abrir a Writer"],
  ])("reads right in %s for an agent the reader cannot open", (locale, line) => {
    show({ handovers: [{ from_agent: null, to_agent: "Writer" }] }, locale);
    expect(screen.getByText(line)).toBeTruthy();
  });

  it("says what the reader cannot open in one register in Spanish", () => {
    expect(Object.values(es).filter((text) => /que no puedes abrir/.test(text))).toEqual([]);
  });

  it("keeps Check again focused while it reads, and ignores a second press", () => {
    const onCheckAgain = vi.fn();
    const failed = Object.assign(new Error("Down"), { status: 500 });
    const view = renderWithProviders(<FleetTransferImpact check={undefined} error={failed} checking={false} onCheckAgain={onCheckAgain} />);
    const button = screen.getByRole("button", { name: "Check again" });
    button.focus();
    fireEvent.click(button);
    // The failed answer is dropped while it is read again.
    view.rerender(<FleetTransferImpact check={undefined} error={null} checking onCheckAgain={onCheckAgain} />);
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Check again" }));
    fireEvent.click(button);
    expect(onCheckAgain).toHaveBeenCalledTimes(1);
  });

  it("opens the reason of a transfer that is not possible", () => {
    const refused = Object.assign(new Error("Their account is off"), { status: 422 });
    renderWithProviders(<FleetTransferImpact check={undefined} error={refused} checking={false} onCheckAgain={vi.fn()} />);
    expect(screen.getByText("Their account is off").closest("details")?.open).toBe(true);
  });
});
