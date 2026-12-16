// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { isBareIdentifier, readableAliases } from "./asset-identifier";

describe("isBareIdentifier (#5869)", () => {
  it.each([
    ["GUID", "50d26d6f-32d9-4b8c-8633-8e3477f6e120"],
    ["upper-case GUID", "5EAC8ACE-BDF4-4E22-9FAF-A1EC79AE545F"],
    ["braced GUID", "{e869cfb8-c7c9-4059-be0c-44c7daf4f853}"],
    ["long hex machine id", "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4"],
    ["0x hex id", "0x00ff12ab34cd56ef"],
    ["numeric id", "123456789"],
    ["blank", "   "],
  ])("treats a %s as an identifier", (_label, value) => {
    expect(isBareIdentifier(value)).toBe(true);
  });

  it.each([
    ["hostname", "lapt-fili-0062"],
    ["FQDN", "laptop-42.corp.example"],
    ["IPv4", "10.0.0.12"],
    ["short hex word", "deadbeef"],
    ["name with digits", "desktop-365p3bm"],
  ])("keeps a %s readable", (_label, value) => {
    expect(isBareIdentifier(value)).toBe(false);
  });
});

describe("readableAliases (#5869)", () => {
  it("drops identifiers and blanks and keeps each readable name once, in order", () => {
    expect(
      readableAliases(["50d26d6f-32d9-4b8c-8633-8e3477f6e120", "lapt-fili-0062.corp.example", "", "LAPT-FILI-0062.corp.example", "10.0.0.12"]),
    ).toEqual(["lapt-fili-0062.corp.example", "10.0.0.12"]);
  });

  it("answers an empty list for no aliases", () => {
    expect(readableAliases(undefined)).toEqual([]);
    expect(readableAliases(["123456"])).toEqual([]);
  });
});
