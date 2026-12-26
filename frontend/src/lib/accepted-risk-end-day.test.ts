// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from "vitest";

import { formatEndDay } from "./accepted-risk-end-day";

describe("formatEndDay", () => {
  it("reads the end of a UTC day as that day, and any other end in the reader's time zone", () => {
    const formatDate = vi.fn(() => "");
    const zoneOf = (iso: string) => {
      formatEndDay({ formatDate }, iso);
      return formatDate.mock.lastCall as unknown as [string, { timeZone?: string }];
    };
    expect(zoneOf("2027-03-12T23:59:59+00:00")[1].timeZone).toBe("UTC");
    expect(zoneOf("2027-03-12T23:59:59Z")[1].timeZone).toBe("UTC");
    expect(zoneOf("2027-03-12T22:59:59+00:00")[1].timeZone).toBeUndefined();
  });
});
