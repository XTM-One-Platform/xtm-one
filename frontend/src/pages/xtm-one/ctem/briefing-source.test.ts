import { describe, expect, it } from "vitest";
import { CTEM_PRODUCT_INFO } from "@/lib/constants";
import { briefingSourceLabel } from "./briefing-source";

describe("briefingSourceLabel", () => {
  it("labels a CTEM case finding with a readable catalog key, never the raw id", () => {
    expect(briefingSourceLabel("ctem_case")).toBe("CTEM case");
  });

  it("labels a correlated finding", () => {
    expect(briefingSourceLabel("both")).toBe("Correlated");
  });

  it("resolves a product to its name", () => {
    expect(briefingSourceLabel("opencti")).toBe(CTEM_PRODUCT_INFO.opencti.name);
    expect(briefingSourceLabel("openaev")).toBe(CTEM_PRODUCT_INFO.openaev.name);
    expect(briefingSourceLabel("opencrq")).toBe(CTEM_PRODUCT_INFO.opencrq.name);
  });

  it("falls back to the raw value for an unknown source", () => {
    expect(briefingSourceLabel("something_new")).toBe("something_new");
  });
});
