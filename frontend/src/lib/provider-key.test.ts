/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

// #5629: every written form of a provider reads under its integration's catalog key, so every place a
// source is drawn shows the configured integration's name and logo (Microsoft Defender XDR), never
// a raw key, "TVM" or "Vulnerability Management".

import { describe, expect, it } from "vitest";
import { INTEGRATION_PROVIDER_NAMES, PROVIDER_LOGOS } from "@/lib/constants";
import { canonicalProvider, providerKey } from "./provider-key";

const DEFENDER_FORMS = [
  "defender",
  "microsoft_defender_tvm",
  "ms-defender",
  "mde",
  "mdatp",
  "Microsoft Defender Vulnerability Management",
  "microsoft defender vulnerability management",
  "microsoft_defender_xdr",
  "Microsoft Defender for Endpoint",
];

describe("providerKey", () => {
  it.each(DEFENDER_FORMS)("reads %s as the Defender integration with its name and logo", (form) => {
    const key = providerKey(form);
    expect(key).toBe("defender");
    expect(INTEGRATION_PROVIDER_NAMES[key as string]).toBe("Microsoft Defender XDR");
    expect(PROVIDER_LOGOS[key as string]).toBeTruthy();
  });

  it("is generic: a vendor or product form of any provider reads its key", () => {
    expect(providerKey("tenable_io")).toBe("tenable");
    expect(providerKey("crowdstrike_falcon")).toBe("crowdstrike");
    expect(providerKey("sentinel_one")).toBe("sentinelone");
    expect(providerKey("insightvm")).toBe("rapid7");
    expect(providerKey("Aikido Security")).toBe("aikido");
  });

  it("never resolves a vendor umbrella word alone", () => {
    expect(providerKey("microsoft_teams_bot")).toBeNull();
    expect(providerKey("google_drive_feed")).toBeNull();
  });

  it("answers null for a string that names no integration, inherited names included", () => {
    expect(providerKey("acme_scanner")).toBeNull();
    expect(providerKey("constructor")).toBeNull();
    expect(providerKey("")).toBeNull();
    expect(providerKey(undefined)).toBeNull();
  });

  it("keeps an unknown string as written", () => {
    expect(canonicalProvider("acme_scanner")).toBe("acme_scanner");
    expect(canonicalProvider("microsoft_defender_tvm")).toBe("defender");
  });
});
