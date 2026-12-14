import { describe, expect, it } from "vitest";

import { formatList } from "./format-list";

describe("formatList", () => {
  it("joins in the viewer's language", () => {
    expect(formatList(["Alpha", "Beta", "Gamma"], "en")).toBe("Alpha, Beta, and Gamma");
    expect(formatList(["Alpha", "Beta"], "fr")).toBe("Alpha et Beta");
    expect(formatList(["Alpha", "Beta"], "es")).toBe("Alpha y Beta");
    // The CE splash headline names the modules this way (#5185, UX round 1 B1).
    expect(formatList(["OpenCTI", "OpenAEV", "OpenCRQ"], "ja")).toBe("OpenCTI、OpenAEV、OpenCRQ");
    expect(formatList(["OpenCTI", "OpenAEV", "OpenCRQ"], "es")).toBe("OpenCTI, OpenAEV y OpenCRQ");
  });

  it("joins with 'or' after a negation when asked for a disjunction (UX #5367 B4)", () => {
    expect(formatList(["question", "owner", "cadence"], "en", "disjunction")).toBe("question, owner, or cadence");
    expect(formatList(["question", "responsable"], "fr", "disjunction")).toBe("question ou responsable");
    expect(formatList(["pregunta", "responsable"], "es", "disjunction")).toBe("pregunta o responsable");
    expect(formatList(["Alpha", "Beta"], "not a locale!", "disjunction")).toBe("Alpha, Beta");
  });

  it("returns a single name alone and nothing for none", () => {
    expect(formatList(["Alpha"], "en")).toBe("Alpha");
    expect(formatList([], "en")).toBe("");
  });

  it("falls back to a comma join on a locale the runtime rejects", () => {
    expect(formatList(["Alpha", "Beta"], "not a locale!")).toBe("Alpha, Beta");
  });
});
