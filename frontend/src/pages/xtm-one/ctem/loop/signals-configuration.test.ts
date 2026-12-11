// The signals configuration rules (#4640): routes, the Configuration button's status dot, the Sources tab states.

import { describe, expect, it } from "vitest";

import type { CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { configurationHref, configurationStatus, intakeRowState, readConfigurationTab } from "./signals-configuration";

function path(over: Partial<CtemSignalPath>): CtemSignalPath {
  return { id: "x", label: "X", default_lens: "inside", listener: false, counts: {}, total: 0, configured: false, ...over };
}

describe("signals configuration routes", () => {
  it("names each tab under /ctem/signals/configuration and keeps a query", () => {
    expect(configurationHref()).toBe("/ctem/signals/configuration/overview");
    expect(configurationHref("sources")).toBe("/ctem/signals/configuration/sources");
    expect(configurationHref("paths", "?path=code_flaw")).toBe("/ctem/signals/configuration/paths?path=code_flaw");
    expect(configurationHref("destinations", "path=x")).toBe("/ctem/signals/configuration/destinations?path=x");
    expect(configurationHref("paths", "?")).toBe("/ctem/signals/configuration/paths");
  });

  it("reads an unknown segment as the Overview, the first tab (#4686 slice 3c)", () => {
    expect(readConfigurationTab("destinations")).toBe("destinations");
    expect(readConfigurationTab("sources")).toBe("sources");
    expect(readConfigurationTab("nope")).toBe("overview");
    expect(readConfigurationTab(undefined)).toBe("overview");
  });
});

describe("the Configuration button's status dot", () => {
  it("is red on a path in error or an integration in error with its intake on", () => {
    expect(configurationStatus([path({ status: "error" })])).toBe("error");
    expect(configurationStatus([], [{ enabled: true, status: "error" }])).toBe("error");
    expect(configurationStatus([], [{ enabled: false, status: "error" }])).toBe("none");
  });

  it("is amber when a webhook listener waits for its secret, else absent", () => {
    const waiting = path({
      id: "code_flaw",
      status: "enabled",
      sources: [
        {
          provider: "github",
          kind: "listener",
          event: "A code scanning alert",
          bound: true,
          integrations: [{ id: "i-1", name: "GitHub", status: "connected", used: true, webhook_secret_set: false, last_delivery_at: null }],
        },
      ],
    });
    expect(configurationStatus([waiting])).toBe("attention");
    expect(configurationStatus([path({ status: "enabled" })])).toBe("none");
  });
});

describe("an integration's state on the Sources tab", () => {
  it("reads off before anything else, then error, then not connected, else reading", () => {
    expect(intakeRowState({ enabled: false, status: "error" })).toBe("off");
    expect(intakeRowState({ enabled: true, status: "error" })).toBe("error");
    expect(intakeRowState({ enabled: true, status: "disconnected" })).toBe("not_connected");
    expect(intakeRowState({ enabled: true, status: "connected" })).toBe("on");
    expect(intakeRowState({ enabled: true })).toBe("on");
  });
});
