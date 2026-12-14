// The CTEM case trigger tile (#5222): a platform_event trigger on the ctem_case.* events.
import { describe, expect, it } from "vitest";
import type { TriggerConfig } from "@/types";
import { CTEM_CASE_EVENTS, CTEM_CASE_TILE, ctemCaseConfig, ctemCaseDraft, isCtemCaseEvent, isCtemCaseTrigger } from "./ctem-case-trigger";
import { triggerTile } from "./ctem-signal-trigger";
import { TRIGGER_ICONS, TRIGGER_LABELS, TRIGGER_TILE_LABELS, TRIGGER_TYPES } from "./constants";
import { platformEventLabel } from "./platform-events";

const cfg = (value: Record<string, unknown>) => value as unknown as TriggerConfig;

describe("CTEM case trigger tile", () => {
  it("lists the 13 case events, each with a catalog label", () => {
    expect(CTEM_CASE_EVENTS).toHaveLength(13);
    for (const event of CTEM_CASE_EVENTS) expect(platformEventLabel(event)).toBeTruthy();
    expect(isCtemCaseEvent("ctem_case.opened")).toBe(true);
    expect(isCtemCaseEvent("ctem_signal.recorded")).toBe(false);
  });

  it("saves every case event when none is picked, the picked ones in catalog order otherwise", () => {
    expect(ctemCaseConfig([])).toEqual({ event: [...CTEM_CASE_EVENTS] });
    expect(ctemCaseConfig(["ctem_case.opened"])).toEqual({ event: "ctem_case.opened" });
    expect(ctemCaseConfig(["ctem_case.resolved", "ctem_case.opened"])).toEqual({ event: ["ctem_case.opened", "ctem_case.resolved"] });
  });

  it("reopens a stored case-only trigger on its tile, with no data change", () => {
    const saved = cfg({ event: ["ctem_case.opened", "ctem_case.sla_breached"] });
    expect(isCtemCaseTrigger("platform_event", saved)).toBe(true);
    expect(triggerTile("platform_event", saved)).toBe(CTEM_CASE_TILE);
    expect(ctemCaseDraft("platform_event", saved)).toEqual(["ctem_case.opened", "ctem_case.sla_breached"]);
  });

  it("keeps on the Platform event tile what the case tile would drop", () => {
    const kept = [
      cfg({ event: ["ctem_case.opened", "run.failed"] }),
      cfg({ event: "ctem_case.opened", filter: { case_id: "x" } }),
      cfg({ event: "ctem_case.opened", once: true }),
      cfg({ event: "ctem_case.opened", expires_at: "2027-01-01T00:00:00Z" }),
      cfg({ event: "ctem_case.opened", scope: "fleet" }),
    ];
    for (const config of kept) expect(triggerTile("platform_event", config)).toBe("platform_event");
    expect(triggerTile("schedule", cfg({ event: "ctem_case.opened" }))).toBe("schedule");
  });

  it("names and draws the tile, and labels every picker tile with a capital", () => {
    expect(TRIGGER_LABELS[CTEM_CASE_TILE]).toBe("CTEM case");
    expect(TRIGGER_ICONS[CTEM_CASE_TILE]).toBeTruthy();
    expect(TRIGGER_ICONS[CTEM_CASE_TILE]).not.toBe(TRIGGER_ICONS.ctem_signal);
    for (const tile of [...TRIGGER_TYPES, "ctem_signal", CTEM_CASE_TILE]) {
      const label = TRIGGER_TILE_LABELS[tile];
      expect(label).toBeTruthy();
      expect(label[0]).toBe(label[0].toUpperCase());
    }
    expect(TRIGGER_TILE_LABELS.schedule).toBe("Schedule");
    expect(TRIGGER_TILE_LABELS.integration_event).toBe("Event");
  });
});
