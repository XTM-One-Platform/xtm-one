import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";

import { useMcpPackageTargets } from "./xtm-mcp-package-download";

type ServerList = {
  enabled: boolean;
  xtmServer?: { enabled: boolean; url: string };
  servers: { provider: string; name: string; connected: boolean; tool_count?: number }[];
};

let serverList: ServerList;

vi.mock("@/components/ui/platform-mcp-server-list", () => ({
  usePlatformMCPServerList: () => serverList,
}));
vi.mock("@/hooks/usePlatformConfig", () => ({
  usePlatformName: () => "XTM One",
}));

const keys = () => renderHook(() => useMcpPackageTargets()).result.current.map((t) => t.key);

describe("useMcpPackageTargets", () => {
  beforeEach(() => {
    serverList = {
      enabled: true,
      xtmServer: { enabled: false, url: "https://x/mcp/xtm" },
      servers: [
        { provider: "opencti", name: "OpenCTI", connected: true, tool_count: 12 },
        { provider: "openaev", name: "OpenAEV", connected: false },
      ],
    };
  });

  it("offers a connected platform with the platform tools server switched off", () => {
    expect(keys()).toEqual(["opencti"]);
  });

  it("puts the platform tools server first when it is on", () => {
    serverList.xtmServer = { enabled: true, url: "https://x/mcp/xtm" };
    expect(keys()).toEqual(["xtm", "opencti"]);
  });

  it("offers no platform while the platform MCP servers are disabled", () => {
    serverList.enabled = false;
    expect(keys()).toEqual([]);
  });

  it("offers nothing with no live server", () => {
    serverList.servers = [{ provider: "opencti", name: "OpenCTI", connected: false }];
    expect(keys()).toEqual([]);
  });
});
