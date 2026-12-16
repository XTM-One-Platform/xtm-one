// The integration a validation reference of a case came from (#4603): the
// catalog name for a catalog key or a spelled-out integration, the key as
// written otherwise.

import { describe, expect, it } from "vitest";
import { validationProviderKey, validationProviderName } from "./validation-provider";

describe("validationProviderKey", () => {
  it("keeps a catalog or module key", () => {
    expect(validationProviderKey("intune")).toBe("intune");
    expect(validationProviderKey("defender")).toBe("defender");
    expect(validationProviderKey("openaev")).toBe("openaev");
    expect(validationProviderKey("OpenCTI")).toBe("opencti");
  });

  it("reads an integration spelled out by its display name", () => {
    expect(validationProviderKey("microsoft_defender_xdr")).toBe("defender");
    expect(validationProviderKey("Microsoft Intune")).toBe("intune");
    expect(validationProviderKey("aikido_security")).toBe("aikido");
  });

  it("reads a vendor or product form under its integration (#5629)", () => {
    for (const form of ["microsoft_defender_tvm", "ms-defender", "mde", "mdatp", "microsoft defender vulnerability management"]) {
      expect(validationProviderKey(form), form).toBe("defender");
      expect(validationProviderName(form), form).toBe("Microsoft Defender XDR");
    }
  });

  it("answers null for a key the catalog does not know, never an inherited name", () => {
    expect(validationProviderKey("acme_scanner")).toBeNull();
    expect(validationProviderKey("constructor")).toBeNull();
    expect(validationProviderKey("")).toBeNull();
    expect(validationProviderKey(undefined)).toBeNull();
  });
});

describe("validationProviderName", () => {
  it("names a known provider as the Integrations catalog does", () => {
    expect(validationProviderName("microsoft_defender_xdr")).toBe("Microsoft Defender XDR");
    expect(validationProviderName("intune")).toBe("Microsoft Intune");
    expect(validationProviderName("openaev")).toBe("OpenAEV");
  });

  it("shows an unknown provider as written", () => {
    expect(validationProviderName("acme_scanner")).toBe("acme_scanner");
  });
});
