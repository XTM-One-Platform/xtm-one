// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { advisoryHref, identityKeys, safeHref, scoreText, softwareName } from "./finding-detail";

describe("finding detail (#5293)", () => {
  it("names the software with its vendor, never twice", () => {
    expect(softwareName({ software_vendor: "google", software_product: "chrome" })).toBe("google chrome");
    expect(softwareName({ software_vendor: "Microsoft", software_product: "Microsoft Edge" })).toBe("Microsoft Edge");
    expect(softwareName({ software_vendor: null, software_product: "lodash" })).toBe("lodash");
    expect(softwareName({ software_vendor: "google", software_product: "" })).toBe("");
  });

  it("reads the server's readable software name first", () => {
    expect(softwareName({ software: "Google Chrome", software_vendor: "google", software_product: "chrome" })).toBe("Google Chrome");
    expect(softwareName({ software: " ", software_vendor: "google", software_product: "chrome" })).toBe("google chrome");
  });

  it("links a CVE and a GitHub advisory to their public record, nothing else", () => {
    expect(advisoryHref("CVE-2026-74985")).toBe("https://www.cve.org/CVERecord?id=CVE-2026-74985");
    expect(advisoryHref("cve-2026-74985")).toBe("https://www.cve.org/CVERecord?id=CVE-2026-74985");
    expect(advisoryHref("GHSA-jf85-cpcp-j695")).toBe("https://github.com/advisories/GHSA-jf85-cpcp-j695");
    expect(advisoryHref("check:tls")).toBeNull();
    expect(advisoryHref("id:f-1")).toBeNull();
  });

  it("follows only an http(s) source link", () => {
    expect(safeHref("https://security.microsoft.com/vulnerabilities/x")).toBe("https://security.microsoft.com/vulnerabilities/x");
    expect(safeHref("javascript:alert(1)")).toBeNull();
    expect(safeHref("/relative")).toBeNull();
    expect(safeHref(null)).toBeNull();
  });

  it("shows a score with one decimal and nothing for none", () => {
    expect(scoreText(9.8)).toBe("9.8");
    expect(scoreText(7)).toBe("7.0");
    expect(scoreText(null)).toBe("");
  });

  it("lists each identity key once, the asset key left out", () => {
    expect(identityKeys({ asset_key: "dev-1", identity_keys: ["dev-1", "LAPT-1", "lapt-1", " ", "10.0.0.4"] })).toEqual(["LAPT-1", "10.0.0.4"]);
    expect(identityKeys({ asset_key: "x", identity_keys: null })).toEqual([]);
  });
});
