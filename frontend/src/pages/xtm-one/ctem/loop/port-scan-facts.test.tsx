// SPDX-License-Identifier: Apache-2.0

// #6698: an asset OpenAEV listed waits for a port scan, and its trace says what the scans already read.
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { CtemSignal } from "@/hooks/api/useCtemSignalsApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { DecisionReason, decisionSentence, nextStepSentence, SIGNAL_STATE_LABEL, signalStateLabel } from "./DecisionReason";
import { portScanFacts } from "./port-scan-facts";
import { SignalTraceBody } from "./SignalLoopTrace";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn() },
}));

const get = vi.mocked(api.get);
const ID = "00000000-0000-0000-0000-000000006698";
const AT = "2026-12-26T02:00:00Z";
const t = (id: string) => id;
const held = { outcome: "to_validate", reason_code: "exposure_not_confirmed", reason_params: {} };
const unnamed = { ...held, reason_params: { open_port: "unnamed" } };
const settled = { outcome: "discarded", reason_code: "no_open_port", reason_params: { count: 65535, protocols: "TCP, UDP" } };

async function renderTrace(evidence: Record<string, unknown>, decision: Record<string, unknown> = held) {
  const signal = {
    id: ID,
    trigger_path: "surface_drift",
    trigger_path_label: "Attack surface change",
    lens: "outside",
    source: { provider: "openaev", external_id: "asset-1" },
    subject: { kind: "asset", ref: "app.example.com", label: "app.example.com" },
    observed_at: AT,
    first_seen_at: AT,
    last_seen_at: AT,
    seen_count: 1,
    evidence,
    state: decision.outcome,
    decision,
    case_id: null,
    recorded_via: "listener",
  } as unknown as CtemSignal;
  get.mockResolvedValue(signal);
  renderWithProviders(
    <MemoryRouter>
      <SignalTraceBody id={ID} />
    </MemoryRouter>,
  );
  return screen.findByTestId("ctem-signal-facts");
}

afterEach(() => {
  get.mockReset();
  vi.restoreAllMocks();
});

describe("a listed asset with no conclusive port scan (#6698)", () => {
  it("reads as waiting, never as unmatched", () => {
    expect(signalStateLabel("to_validate", held)).toBe("Waiting for a port scan");
    expect(signalStateLabel("to_validate", { outcome: "to_validate", reason_code: "version_not_verified" })).toBe("Unmatched");
    expect(nextStepSentence(held, t)).toBe("Becomes a case once OpenAEV finds a port open on it");
  });

  it("says an open port was found while OpenAEV has not named it (UX r1 B4)", () => {
    expect(signalStateLabel("to_validate", unnamed)).toBe("Waiting for the port name");
    expect(decisionSentence(unnamed, t)).toBe("Exposure not confirmed: a port scan found an open port, OpenAEV has not named it yet");
    expect(nextStepSentence(unnamed, t)).toBe("Becomes a case at the next read of this scan, even if the port has no name by then");
    const read = { inject_id: "i1", result: "open", read_at: AT, protocols: ["tcp"], count: 1000 };
    const id = (evidence: Record<string, unknown>) => portScanFacts({ port_scan_reads: [read], ...evidence })[0]?.id;
    expect(id({ port_scans_due: ["i1"] })).toBe("Port open, not named by OpenAEV yet");
    expect(id({ open_port_unnamed: true })).toBe("Port open, not named by OpenAEV yet");
    expect(id({ open_port_unnamed: true, ports: ["443/tcp"] })).toBe("Port open");
    expect(id({ ports: ["443/tcp"] })).toBe("Port open");
  });

  // The state shares a 196 px cell with its reason: a longer label is cut by the column and leaves the reason no room.
  it.each([
    ["en", en, 25],
    ["es", es, 25],
    ["fr", fr, 25],
    ["ja", ja, 12],
  ] as const)("keeps every signal state short enough for its column in %s (UX r2 B5)", (_locale, catalog, most) => {
    const words = catalog as Record<string, string>;
    const waiting = [signalStateLabel("to_validate", held), signalStateLabel("to_validate", unnamed), "Waiting for OpenCTI", "Waiting for a case"];
    const drawn = [...Object.values(SIGNAL_STATE_LABEL), ...waiting].map((label) => words[label] ?? `${label}: no translation in the catalog`);
    expect(drawn.filter((label) => label.length > most)).toEqual([]);
  });

  it("draws the scans read, the newest first, and drops an unknown shape", () => {
    const facts = portScanFacts({
      port_scan_reads: [
        { result: "no_answer", read_at: "2026-12-25T02:00:00Z", protocols: ["tcp"], count: 1000 },
        { result: "none_open", read_at: AT, protocols: ["tcp", "udp"], count: 1000 },
        { result: "other", read_at: "2026-12-26T03:00:00Z" },
        null,
      ],
    });
    expect(facts.map((fact) => fact.at)).toEqual([AT, "2026-12-25T02:00:00Z"]);
    expect(facts[0]?.params).toEqual({ count: 1000, shown: "1K", protocols: "TCP and UDP" });
    expect(facts[0]?.exact.shown).toBe("1,000");
    expect(portScanFacts({})).toEqual([]);
    expect(portScanFacts(null)).toEqual([]);
  });

  it("never counts zero ports when the scan does not say its width (UX r1 A2)", () => {
    expect(portScanFacts({ port_scan_reads: [{ result: "none_open", read_at: AT, count: 0 }] })[0]?.id).toBe("No port open among the ports scanned");
  });

  it("draws the reason's count compact, its exact value in a focusable tooltip (UX r1 B1)", () => {
    renderWithProviders(<DecisionReason state="discarded" decision={settled} />);
    const text = screen.getByText("Not exposed: 65.5K ports scanned over TCP and UDP, none open");
    expect(text).toHaveAttribute("tabindex", "0");
    const seen: Record<string, unknown>[] = [];
    decisionSentence(settled, (id, values) => (seen.push(values ?? {}), id), undefined, { locale: "en", exact: true });
    expect(seen[0]).toMatchObject({ shown: "65,535" });
  });

  it("draws every scan of one pass, all with one date, with no key clash (UX r1 B3)", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const scan = { result: "none_open", read_at: AT, protocols: ["tcp"] };
    const facts = await renderTrace({ port_scan_reads: [{ ...scan, inject_id: "a", count: 1000 }, { ...scan, inject_id: "b", count: 200 }, { ...scan, inject_id: "c", count: 65535 }] });
    const block = within(facts).getByTestId("ctem-signal-facts-port-scans");
    expect(within(block).getAllByText(/^No port open: /)).toHaveLength(3);
    expect(within(block).getByText("No port open: 65.5K ports scanned over TCP")).toHaveAttribute("tabindex", "0");
    expect(errors.mock.calls.filter((call) => String(call[0]).includes("same key"))).toEqual([]);
  });

  it("never draws the OpenAEV asset ids or the scan bookkeeping (UX r1 B2)", async () => {
    await renderTrace({
      finding_value: "203.0.113.7:443",
      finding_asset_ids: ["0d2c6f1e-7a55-4a39-9c7e-1b7f3f0c2a11"],
      port_scans_due: ["due-scan-id"],
      port_scans_looked_at: "looked-at-stamp",
    });
    expect(document.body.textContent).toContain("203.0.113.7:443");
    for (const hidden of ["0d2c6f1e", "due-scan-id", "looked-at-stamp"]) expect(document.body.textContent).not.toContain(hidden);
  });
});
