import { describe, expect, it } from "vitest";
import type { GatewayUsageOverview } from "@/types";
import { costSeries, errorShare, readableScopes } from "./gateway-usage";

const overview = (fields: Partial<GatewayUsageOverview>): GatewayUsageOverview => ({
  gateway_url: "https://gw.example.com",
  auth: "platform_identity",
  per_person: true,
  can_read_platform: false,
  ...fields,
});

describe("readableScopes", () => {
  it("opens on the reader's own usage, then the platform's for those who may read it", () => {
    expect(readableScopes(overview({}))).toEqual(["me"]);
    expect(readableScopes(overview({ can_read_platform: true }))).toEqual(["me", "platform"]);
  });

  it("offers only the platform's usage when an API token makes everyone one caller", () => {
    expect(readableScopes(overview({ auth: "api_token", per_person: false, can_read_platform: true }))).toEqual(["platform"]);
    expect(readableScopes(overview({ auth: "api_token", per_person: false }))).toEqual([]);
  });
});

describe("usage figures", () => {
  it("has no error share without a call", () => {
    expect(errorShare(0, 0)).toBeNull();
    expect(errorShare(4, 1)).toBe(0.25);
  });

  it("leaves the days the gateway did not price out of the cost chart", () => {
    const day = { requests: 1, errors: 0, input_tokens: 1, output_tokens: 1, cached_input_tokens: 0, cache_write_input_tokens: 0 };
    expect(
      costSeries(
        [
          { ...day, day: "2026-12-01", cost_usd: null },
          { ...day, day: "2026-12-02", cost_usd: 1.5 },
        ],
        "Cost",
      ),
    ).toEqual([{ date: "2026-12-02", model: "Cost", cost: 1.5 }]);
  });
});
