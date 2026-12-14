// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { findingCaption, findingValue } from "./finding-value";

describe("findingValue (#5242)", () => {
  it("reads the server's main value first", () => {
    expect(findingValue({ main_value: "135.148.64.35:443 (http)", title: "PORTSCAN 135.148.64.35:443 (http) on host.example", finding_key: "id:1" })).toBe(
      "135.148.64.35:443 (http)",
    );
  });

  it("falls back to the title, then the key, on a row an older server answered", () => {
    expect(findingValue({ title: "Weak TLS", finding_key: "check:tls" })).toBe("Weak TLS");
    expect(findingValue({ main_value: " ", title: null, finding_key: "CVE-2024-0001" })).toBe("CVE-2024-0001");
  });

  it("never prints a raw source id key (#5284)", () => {
    expect(findingValue({ main_value: "id:1418672846", title: null, finding_key: "id:1418672846", asset_key: "filigran/portal" })).toBe(
      "filigran/portal",
    );
    expect(findingValue({ title: null, finding_key: "id:1418672846" })).toBe("");
  });
});

describe("findingCaption (#5245)", () => {
  it("shows a vulnerability's title without the asset it ends on", () => {
    expect(
      findingCaption({
        main_value: "CVE-2024-6387 openssh 8.9p1",
        title: "OpenSSH regreSSHion remote code execution on app-portal-01",
        title_bare: "OpenSSH regreSSHion remote code execution",
        finding_key: "CVE-2024-6387",
      }),
    ).toBe("OpenSSH regreSSHion remote code execution");
  });

  it("hides a caption the value already says", () => {
    expect(
      findingCaption({
        main_value: "AWS access key (a3f9c2d1)",
        title: "AWS access key on app-portal-01",
        title_bare: "AWS access key",
        finding_key: "code:aws-key",
      }),
    ).toBe("");
    expect(
      findingCaption({
        main_value: "135.148.64.35:443 (http)",
        title: "PORTSCAN 135.148.64.35:443 (http) on host.example",
        title_bare: "PORTSCAN 135.148.64.35:443 (http)",
        finding_key: "id:1",
      }),
    ).toBe("");
  });
});
