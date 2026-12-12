// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { findingValue } from "./finding-value";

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
});
